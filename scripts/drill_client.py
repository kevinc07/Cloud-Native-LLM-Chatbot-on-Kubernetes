#!/usr/bin/env python3
"""演練用 client:持續送「有編號」的訊息到 /chat,逐筆記錄時間 / 狀態碼 / 延遲,事後核對有沒有遺失。只用標準函式庫。

  kubectl port-forward deploy/chatbot-backend 8000:8000          # 另一個終端機
  python3 scripts/drill_client.py write  --out run.jsonl --seconds 60 --interval 0.1
  python3 scripts/drill_client.py verify --out run.jsonl         # 回報成功(200)的編號是不是都還在
  python3 scripts/drill_client.py stats  --out run.jsonl [--since EPOCH] [--until EPOCH]

務必搭配 FAKE_LLM=true:否則會真的打 Gemini、花額度,而且 LLM 的延遲會蓋過要量的東西。
"""
import argparse
import json
import sys
import time
import urllib.error
import urllib.request
import uuid

USER = "drill"


def call(base, method, path, body=None, timeout=40):
    req = urllib.request.Request(
        base + path, method=method, data=json.dumps(body).encode() if body else None,
        headers={"X-User-Id": USER, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.load(r)
    except urllib.error.HTTPError as e:
        return e.code, None
    except OSError as e:
        return 0, str(e)  # 連線失敗 / client 端逾時


def load(path):
    with open(path) as f:
        return [json.loads(line) for line in f]


def write(a):
    cid, n, end = a.cid or "drill-" + uuid.uuid4().hex[:12], 0, time.time() + a.seconds
    with open(a.out, "w") as f:
        while time.time() < end and (a.count == 0 or n < a.count):
            n += 1
            t = time.time()
            status, _ = call(a.base, "POST", "/chat", {"message": f"msg-{n:05d}", "conversation_id": cid})
            f.write(json.dumps({"n": n, "t": round(t, 3), "ms": round((time.time() - t) * 1000, 1),
                                "status": status, "cid": cid}) + "\n")
            f.flush()
            time.sleep(a.interval)
    stats(a)


def pct(xs, p):
    return xs[min(len(xs) - 1, int(len(xs) * p))]


def stats(a):
    rows = [r for r in load(a.out) if a.since <= r["t"] <= a.until]
    if not rows:
        return print("no rows")
    ms = sorted(r["ms"] for r in rows)
    codes = {}
    for r in rows:
        codes[r["status"]] = codes.get(r["status"], 0) + 1
    print(f"requests={len(rows)} status={codes} p50={pct(ms, .5)}ms p95={pct(ms, .95)}ms max={ms[-1]}ms "
          f"slower_than_400ms={sum(m > 400 for m in ms)}")


def verify(a):
    rows = load(a.out)
    status, conv = call(a.base, "GET", "/conversations/" + rows[0]["cid"])
    if status != 200:
        sys.exit(f"FAIL: cannot read conversation back (status {status})")
    stored = [m["content"] for m in conv["messages"] if m["role"] == "user"]
    acked = {f"msg-{r['n']:05d}" for r in rows if r["status"] == 200}
    failed = {f"msg-{r['n']:05d}" for r in rows if r["status"] != 200}
    lost = sorted(acked - set(stored))
    print(f"acknowledged={len(acked)} stored={len(stored)} lost={len(lost)} duplicated={len(stored) - len(set(stored))} "
          f"failed_to_client={len(failed)} failed_but_stored={len(failed & set(stored))} in_order={stored == sorted(stored)}")
    if lost:
        sys.exit(f"FAIL: lost {lost[:10]}")


p = argparse.ArgumentParser()
p.add_argument("cmd", choices=["write", "verify", "stats"])
p.add_argument("--out", required=True)
p.add_argument("--base", default="http://127.0.0.1:8000")
p.add_argument("--cid", default="")
p.add_argument("--seconds", type=float, default=60)
p.add_argument("--count", type=int, default=0)
p.add_argument("--interval", type=float, default=0.1)
p.add_argument("--since", type=float, default=0)
p.add_argument("--until", type=float, default=float("inf"))
args = p.parse_args()
{"write": write, "verify": verify, "stats": stats}[args.cmd](args)

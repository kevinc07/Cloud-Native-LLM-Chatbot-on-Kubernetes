# Backup and Restore Drill

**Question:** if the conversation database is deleted, can it be restored completely, and how long does it take?

**Answer:** yes. In 3 rounds, on AKS, 20,000 conversations were restored with an identical content hash in **7.2–8.0 s**.

Replication does not replace backups: a mistaken delete is copied to every replica immediately.

## RPO and RTO

| | Meaning | Target | Measured |
|---|---|---|---|
| **RPO** | How much recent data may be lost | 24 h (one backup per day) | Everything written after the last backup is lost, confirmed in all 3 k3s rounds. **Backups are started by hand, so the real RPO is the time since someone last ran the script.** |
| **RTO** | How long until service is back | 15 min | The restore command took 7.2–8.0 s on AKS. Time to notice the problem and decide to restore: not measured (未量測). |

## Environment

Measured 2026-12-19 on **AKS** (20,000 conversations, 70.7 MB) and on a **local single-node k3s cluster** (20,018 conversations, 71.4 MB), both with the 3-member replica set. On AKS the drill used a separate database, `chatbot_drill`, so real conversations were never deleted. The generated text is repetitive and compresses unusually well, so real backups will be larger for the same data. AKS is slower because the backup is streamed between the cluster and the laptop.

## Results

| Cluster | Round | Backup | Archive | After delete | Restore | Content hash vs. before |
|---|---|---|---|---|---|---|
| AKS | 1 | 3.83 s | 3.26 MB | 0 conversations | 7.32 s | identical |
| AKS | 2 | 3.38 s | 3.26 MB | 0 conversations | 7.98 s | identical |
| AKS | 3 | 3.23 s | 3.26 MB | 0 conversations | 7.16 s | identical |
| k3s | 1 | 0.94 s | 3.25 MB | 0 conversations | 1.40 s | identical |
| k3s | 2 | 0.52 s | 3.25 MB | 0 conversations | 1.00 s | identical |
| k3s | 3 | 0.55 s | 3.25 MB | 0 conversations | 1.04 s | identical |

The hash is MongoDB's `dbHash` of the `conversations` collection. Each k3s round also checked that:

- a 50-message conversation returned 404 through the API after the delete, and came back complete and in order after the restore
- a conversation written after the backup was gone after the restore, as expected (that is the RPO)
- all indexes came back, and the Redis history cache was empty
- with `KEEP=2`, the third backup removed the oldest one

## Scripts

Both run the MongoDB tools inside a mongo pod and stream the data, so nothing needs to be installed locally and no password leaves the cluster.

- **`scripts/backup.sh`** writes `backups/chatbot-<UTC time>.archive.gz` and keeps the newest 7 (`KEEP`). It writes to a temporary name and checks the archive first, so a failed backup never replaces or deletes a good one.
- **`scripts/restore.sh <file|latest> --yes`** replaces the database, then clears cached history from Redis, which would otherwise show the old state. Without `--yes` it only prints what it would do, including the target cluster.

Backups contain full conversations. They are readable only by you (mode 600) and `backups/` is in `.gitignore`.

## Reproduce

**This deletes data. Use a test cluster and check the context first:**

```bash
kubectl config current-context
```

```bash
scripts/backup.sh
```

Delete the database:

```bash
kubectl exec mongo-0 -c mongo -- bash -c 'mongosh --quiet "mongodb://$(echo $MONGO_TOOLS_HOST | cut -d/ -f2)/chatbot?replicaSet=rs0" -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" --authenticationDatabase admin --eval "db.dropDatabase()"'
```

```bash
time scripts/restore.sh latest --yes
```

With `scripts/drill_client.py`, run `write` before the backup and `verify` after the restore to check a conversation end to end.

## Known limitations

- No schedule: backups are manual.
- Backups stay on the machine that ran the script. There is no off-site copy and no encryption.
- `mongodump` runs without `--oplog`, so a backup taken under load is not one single point in time. Each conversation is one document, so each is consistent on its own.

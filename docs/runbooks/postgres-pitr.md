# Runbook: PostgreSQL point-in-time recovery

**When:** accidental `DELETE`/`DROP`, a bad migration, or corrupted data. **Not for** a dead primary: promote the
replica instead (streaming replica, async, a few seconds behind).

**Objectives (local stack):** RPO about 1-2 min (`archive_timeout=60s` + 15 s WAL sync), RTO = base-backup restore + WAL replay (minutes for GBs).

**Rehearse it.** `make pitr-drill` inserts a marker row, deletes it, restores to the moment before the delete into a throw-away instance and checks the row came back (about 90 s). Run it after any change to the backup path; an untested backup is not a backup.

## 1. Stop the bleeding
Pause the writer that caused it (scale the API / job to 0) so the damage stops growing. Note the **exact time** just *before* the bad change (UTC).

## 2. Restore into a separate instance
```bash
scripts/pitr_restore.sh "2026-01-11 10:29:30+00"        # or: latest
docker logs -f pricing-pitr                              # wait for "database system is ready to accept connections"
psql -h localhost -p 5440 -U pricing pricing
```
The script picks the newest base backup, pulls the WAL from MinIO and recovers to the target into a throw-away container
(`pricing-pitr`, port **5440**). The live primary is never touched. Pass a base-backup id as the second argument to use an older one. The restored instance runs with `max_connections=200` (override with `RESTORE_MAX_CONNECTIONS`): Postgres refuses to recover with a lower value than the primary had.

## 3. Verify, then repair
Check the data you need is back (`SELECT count(*) ...`). Then either:
* **Surgical** (preferred): `pg_dump -t <table> --data-only` from port 5440 and load only the lost rows into the live primary.
* **Full cut-over** (last resort, loses everything since the target time): point `DATABASE_URL` at the recovered instance, rebuild the replica from it.

## 4. Afterwards
Remove the recovery instance (`docker rm -f pricing-pitr && docker volume rm pricing-pitr-data`) and write down what happened. `config_audit` is append-only, so the audit trail up to the incident is intact.

## Backups look unhealthy?
`docker compose logs postgres-backup`: there should be a `base backup <ts> uploaded` line every 6 h and no repeating errors.
`aws --endpoint-url http://localhost:9000 s3 ls s3://backups/postgres/base/` should show up to 7 backups.
In Kubernetes the same job is done by CloudNativePG (`kubectl cnpg backup`, recovery via a `bootstrap.recovery` Cluster with `recoveryTarget.targetTime`).

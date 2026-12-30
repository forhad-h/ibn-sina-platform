# Backups and restore

Everything Ibn Sina keeps is in Postgres: documents and their chunks and embeddings, conversations, entities,
briefings and their rendered files (with `IBN_SINA_ARTIFACT_STORE=postgres`), schedules, analyses and the
hash-chained audit log. A Postgres dump is a complete backup. Two things live outside it: the briefing signing key
(keep your PKCS#12 file and its password with your other key material) and, with the default local artifact store,
the rendered briefing files under `IBN_SINA_DATA_DIR`.

## Kubernetes (Helm)

With the replicated database, `replicatedPostgresql.objectStore` also sends a base backup and every transaction log
to an S3-compatible bucket, so the database can be rebuilt up to the last few seconds, or to a chosen time, in another
cluster. Setting it up and rebuilding from it are in docs/kubernetes.md ("Continuous backups to object storage").
The nightly dump below still works alongside it.

`backup.enabled: true` (on in `values-production.yaml`) adds a CronJob that runs `pg_dump --format=custom` every
night at 02:15 against `IBN_SINA_DATABASE_URL`, checks the dump is readable with `pg_restore --list`, and keeps the
last 7 days on a volume (`ibn-sina-backups`, kept when the chart is uninstalled). Change `backup.schedule`,
`backup.keepDays`, `backup.storage` or point `backup.existingClaim` at your own volume. Copy the dumps somewhere
outside the cluster as well (object storage, another site): a volume in the same cluster doesn't survive losing
the cluster.

Take a backup now:

```sh
kubectl -n ibn-sina create job backup-now --from=cronjob/ibn-sina-backup
kubectl -n ibn-sina wait --for=condition=complete job/backup-now
```

## A copy outside the cluster, with no storage account

A volume in the same cluster doesn't survive losing the cluster. Without object storage or another site, pull the
dumps to a machine you control and keep them there (a backup server, an offline disk, a host in another room):

```sh
scripts/backup-pull.sh --to /srv/ibn-sina-backups                                   # the newest dump
scripts/backup-pull.sh --to /srv/ibn-sina-backups --all                             # every dump on the volume
scripts/backup-pull.sh --to /mnt/offline --encrypt-passfile ~/.ibn-sina-backup-pass # encrypted before it's written
```

It needs only `kubectl` access to the namespace. It starts a short-lived pod that mounts the backup volume
read-only (non-root, no privileges), copies each dump out, checks it against a SHA-256 taken inside the cluster,
writes a `.sha256` file beside it and removes the pod. With `--encrypt-passfile` the dump is encrypted with
`openssl` (AES-256, PBKDF2) before it touches the disk; keep the passphrase apart from the copies. Decrypt with
`openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass file:PASSFILE -in X.dump.enc -out X.dump`, then restore
as below. Run it from cron on that machine a while after the nightly backup (for example 03:00). A dump already
there with the same checksum isn't copied again, so `--all` every night only adds the new ones. To keep the
copies to your own retention, add `--keep-days N` (drop copies taken more than N days ago, by the time in the file
name) and or `--keep N` (keep the newest N); old copies go only after a successful pull, the newest copy always
stays, and only files the script writes are touched. `--prune-only` applies the same rules without contacting the
cluster:

```sh
# crontab on the backup machine
0 3 * * *  /opt/ibn-sina/scripts/backup-pull.sh --to /srv/ibn-sina-backups --all \
             --encrypt-passfile /etc/ibn-sina/backup-pass --keep-days 90
```

The dumps hold every document, so treat the copies like the database: an encrypted disk or `--encrypt-passfile`,
and access limited to the people who may restore.

## Restoring

1. Stop the API so nothing writes during the restore: `kubectl -n ibn-sina scale deployment/ibn-sina-api --replicas=0`
   (and pause the HPA, or set `autoscaling.enabled=false` for the duration).
2. Restore the dump into an empty database (drop and recreate it, or use a new one and change
   `IBN_SINA_DATABASE_URL`): `pg_restore --no-owner --no-privileges --exit-on-error -d <database> <dump>`. The
   pgvector extension is in the dump; the database server needs pgvector installed. Where you restore as a user that
   isn't a superuser (a managed database, or the replicated one), have an administrator run `CREATE EXTENSION
   vector` in the new database first, and leave the extension's comment out of the restore:
   `pg_restore --list <dump> | grep -v ' COMMENT - EXTENSION ' > list` then add `--use-list=list` to the command.
3. Start the API again and check the audit chain: `kubectl -n ibn-sina exec deploy/ibn-sina-api -- ibn-sina audit
   verify`. It walks every record; a restore that lost or changed records shows up as a broken chain. Compare the
   `head` hash with one you anchored elsewhere before the incident, if you keep one.

## Docker Compose

```sh
docker compose exec -T db pg_dump -U ibnsina --format=custom --no-owner ibnsina > ibn-sina-$(date -u +%Y%m%d).dump
docker compose exec -T db pg_restore -U ibnsina --no-owner --exit-on-error -d ibnsina < ibn-sina-YYYYMMDD.dump
```

Run the backup from cron on the host, copy the files off the host, and back up `data/` too if briefings use the
local artifact store.

## Tested

The CI `kubernetes` job installs the chart with backups on, loads data (the smoke test ingests the samples, asks a
question and renders a signed briefing), then `scripts/k8s_restore_drill.sh` starts a backup from the CronJob,
restores the newest dump into a fresh database, checks that documents, chunks, briefings, briefing files and audit
records match the live database row for row, and runs `ibn-sina audit verify` against the restored copy. Then
`scripts/backup_offsite_drill.sh` pulls the newest dump off the cluster with `backup-pull.sh`, encrypted, decrypts
it on the CI machine, restores it into a Postgres outside the cluster and checks the same tables row for row. A
second pull must skip the dump already copied. `tests/test_backup_pull.py` checks the retention rules on dated
files.

Not tested: restoring onto a managed Postgres, a dump of a large corpus (the custom format compresses, but restore
time grows with the vector index), copying to object storage or another site (left to your tooling), and
`backup-pull.sh` against a real cluster's storage class (CI uses kind's local volumes).

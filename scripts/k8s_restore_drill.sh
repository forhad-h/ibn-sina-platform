#!/usr/bin/env bash
# Backup and restore drill for the Helm chart with backup.enabled=true and the in-cluster Postgres, single or
# replicated (CI runs it on kind after scripts/k8s_smoke.sh has loaded data): take a backup now from the CronJob,
# restore the newest dump into a fresh database as the app user (not a superuser, as on a managed database), and
# check that the restored copy has the same documents, briefings and audit records and that its audit chain still
# verifies.
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
k() { kubectl -n "$NS" "$@"; }
if k get "statefulset/$REL-db" >/dev/null 2>&1; then   # the single in-cluster Postgres
  db_host="$REL-db"; db_secret="$REL-db"; user_key=POSTGRES_USER; pass_key=POSTGRES_PASSWORD
  psql_db() { k exec "statefulset/$REL-db" -- sh -c "psql -U \"\$POSTGRES_USER\" -d $1 -tAc \"$2\""; }
else                                                  # the replicated one (CloudNativePG): superuser on the primary
  pg="$REL-pg"; db_host="$pg-rw"; user_key=username; pass_key=password
  db_secret=$(k get "clusters.postgresql.cnpg.io/$pg" -o jsonpath='{.spec.bootstrap.initdb.secret.name}')
  psql_db() { k exec "$(k get "clusters.postgresql.cnpg.io/$pg" -o jsonpath='{.status.currentPrimary}')" -c postgres -- \
    psql -U postgres -d "$1" -tAc "$2"; }
fi
db_user=$(k get secret "$db_secret" -o jsonpath="{.data.$user_key}" | base64 -d)
db_pass=$(k get secret "$db_secret" -o jsonpath="{.data.$pass_key}" | base64 -d)

job="$REL-backup-drill-$(date +%s)"
k create job "$job" --from="cronjob/$REL-backup"
k wait --for=condition=complete "job/$job" --timeout=300s
k logs "job/$job" | tail -n 5
echo "ok: backup job finished"

psql_db postgres "DROP DATABASE IF EXISTS ibnsina_restore" >/dev/null
psql_db postgres "CREATE DATABASE ibnsina_restore OWNER $db_user" >/dev/null
psql_db ibnsina_restore "CREATE EXTENSION IF NOT EXISTS vector" >/dev/null   # extensions need a superuser
restore="$REL-restore-drill-$(date +%s)"
k apply -f - <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  name: $restore
spec:
  backoffLimit: 0
  template:
    metadata:
      labels:
        app.kubernetes.io/component: backup
        app.kubernetes.io/instance: $REL
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: 999, runAsGroup: 999, fsGroup: 999, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: restore
          image: pgvector/pgvector:pg16
          env:
            - {name: PGUSER, valueFrom: {secretKeyRef: {name: $db_secret, key: $user_key}}}
            - {name: PGPASSWORD, valueFrom: {secretKeyRef: {name: $db_secret, key: $pass_key}}}
          command: ["sh", "-ec"]
          args:
            - |
              latest=\$(ls -1t /backups/ibn-sina-*.dump | head -n 1)
              echo "restoring \$latest"
              # as the app user: leave out what only an extension's owner may do (its comment)
              pg_restore --list "\$latest" | grep -v ' COMMENT - EXTENSION ' > /tmp/restore.list
              pg_restore --no-owner --no-privileges --exit-on-error --use-list=/tmp/restore.list \
                -h $db_host -d ibnsina_restore "\$latest"
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}}
          volumeMounts:
            - {name: backups, mountPath: /backups, readOnly: true}
            - {name: tmp, mountPath: /tmp}
      volumes:
        - name: backups
          persistentVolumeClaim: {claimName: $REL-backups}
        - name: tmp
          emptyDir: {}
YAML
k wait --for=condition=complete "job/$restore" --timeout=300s
k logs "job/$restore" | tail -n 3
echo "ok: newest dump restored into ibnsina_restore"

for table in documents document_chunks briefings briefing_artifacts audit_log; do
  a=$(psql_db ibnsina "SELECT count(*) FROM $table")
  b=$(psql_db ibnsina_restore "SELECT count(*) FROM $table")
  [ "$a" = "$b" ] || { echo "$table: $a rows live, $b restored"; exit 1; }
  echo "ok: $table has $b rows in the restored copy, as live"
done
[ "$(psql_db ibnsina_restore "SELECT count(*) FROM documents")" -gt 0 ] || { echo "nothing was restored"; exit 1; }

k exec "deploy/$REL-api" -- env "IBN_SINA_DATABASE_URL=postgresql://$db_user:$db_pass@$db_host:5432/ibnsina_restore" \
  ibn-sina audit verify | tee /tmp/restored-audit.json
grep -q '"ok": true' /tmp/restored-audit.json
echo "ok: the restored audit chain verifies"
echo "restore drill: all checks passed"

#!/usr/bin/env bash
# Backup and restore drill for the Helm chart with backup.enabled=true and the in-cluster Postgres (CI runs it on
# kind after scripts/k8s_smoke.sh has loaded data): take a backup now from the CronJob, restore the newest dump into
# a fresh database, and check that the restored copy has the same documents, briefings and audit records and that
# its audit chain still verifies.
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
k() { kubectl -n "$NS" "$@"; }
psql_db() { k exec "statefulset/$REL-db" -- sh -c "psql -U \"\$POSTGRES_USER\" -d $1 -tAc \"$2\""; }

job="$REL-backup-drill-$(date +%s)"
k create job "$job" --from="cronjob/$REL-backup"
k wait --for=condition=complete "job/$job" --timeout=300s
k logs "job/$job" | tail -n 5
echo "ok: backup job finished"

k exec "statefulset/$REL-db" -- sh -c 'dropdb -U "$POSTGRES_USER" --if-exists ibnsina_restore && createdb -U "$POSTGRES_USER" ibnsina_restore'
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
          envFrom:
            - secretRef: {name: $REL-db}
          command: ["sh", "-ec"]
          args:
            - |
              latest=\$(ls -1t /backups/ibn-sina-*.dump | head -n 1)
              echo "restoring \$latest"
              PGPASSWORD="\$POSTGRES_PASSWORD" pg_restore --no-owner --no-privileges --exit-on-error \
                -h $REL-db -U "\$POSTGRES_USER" -d ibnsina_restore "\$latest"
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

db_user=$(k get secret "$REL-db" -o jsonpath='{.data.POSTGRES_USER}' | base64 -d)
db_pass=$(k get secret "$REL-db" -o jsonpath='{.data.POSTGRES_PASSWORD}' | base64 -d)
k exec "deploy/$REL-api" -- env "IBN_SINA_DATABASE_URL=postgresql://$db_user:$db_pass@$REL-db:5432/ibnsina_restore" \
  ibn-sina audit verify | tee /tmp/restored-audit.json
grep -q '"ok": true' /tmp/restored-audit.json
echo "ok: the restored audit chain verifies"
echo "restore drill: all checks passed"

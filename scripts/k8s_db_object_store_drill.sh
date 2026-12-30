#!/usr/bin/env bash
# Disaster recovery drill for the replicated database's object storage backups (replicatedPostgresql.objectStore,
# Barman Cloud plugin; CI: an in-cluster RustFS bucket, deploy/kind/rustfs.yaml). Checks that transaction logs are
# being archived, takes a base backup, writes a marker row after it, and then builds a second install in a new
# namespace whose database is rebuilt from the bucket alone. The rebuilt database must have the same documents,
# briefings and audit records, the marker row (replayed from the archived logs, not the base backup), a verifying
# audit chain, and must archive its own logs under its own name.
#   IBN_SINA_NAMESPACE (ibn-sina)  IBN_SINA_RELEASE (ibn-sina)  DR_NAMESPACE (ibn-sina-dr)
#   S3_SECRET (ibn-sina-s3: a Secret with ACCESS_KEY_ID and ACCESS_SECRET_KEY, in IBN_SINA_NAMESPACE)
#   DR_HELM_ARGS (extra helm arguments for the rebuilt install: the same bucket settings as the source)
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
DR="${DR_NAMESPACE:-ibn-sina-dr}"
PG="$REL-pg"
k() { kubectl -n "$NS" "$@"; }
kd() { kubectl -n "$DR" "$@"; }
primary_of() { kubectl -n "$1" get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.currentPrimary}'; }
sql() {  # sql NAMESPACE QUERY: as the superuser on that namespace's primary, in the app database
  kubectl -n "$1" exec "$(primary_of "$1")" -c postgres -- psql -U postgres -d "$db" -tA -v ON_ERROR_STOP=1 -c "$2"
}
archiving() { kubectl -n "$1" get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.conditions[?(@.type=="ContinuousArchiving")].status}'; }

k wait --for=condition=Ready "clusters.postgresql.cnpg.io/$PG" --timeout=600s
db=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.spec.bootstrap.initdb.database}')
for _ in $(seq 1 60); do [ "$(archiving "$NS")" = True ] && break; sleep 5; done
[ "$(archiving "$NS")" = True ] || { k get "clusters.postgresql.cnpg.io/$PG" -o yaml | sed -n '/^status:/,$p' | head -60; echo "transaction logs are not being archived"; exit 1; }
echo "ok: transaction logs are being archived to the bucket"

backup="$PG-drill-$(date +%s)"
k apply -f - >/dev/null <<YAML
apiVersion: postgresql.cnpg.io/v1
kind: Backup
metadata:
  name: $backup
spec:
  cluster: {name: $PG}
  method: plugin
  pluginConfiguration: {name: barman-cloud.cloudnative-pg.io}
YAML
for _ in $(seq 1 120); do
  phase=$(k get "backups.postgresql.cnpg.io/$backup" -o jsonpath='{.status.phase}')
  [ "$phase" = completed ] && break
  [ "$phase" = failed ] && { k get "backups.postgresql.cnpg.io/$backup" -o yaml | sed -n '/^status:/,$p'; echo "the base backup failed"; exit 1; }
  sleep 5
done
[ "$phase" = completed ] || { echo "the base backup did not finish in 10 minutes (phase: $phase)"; exit 1; }
echo "ok: base backup $backup written to the bucket"

marker="object-store-$(date +%s)"
sql "$NS" "CREATE TABLE IF NOT EXISTS dr_drill (marker text PRIMARY KEY); INSERT INTO dr_drill VALUES ('$marker')" >/dev/null
wal=$(sql "$NS" "SELECT pg_walfile_name(pg_switch_wal())")
for _ in $(seq 1 60); do
  [ "$(sql "$NS" "SELECT coalesce(last_archived_wal, '') >= '$wal' FROM pg_stat_archiver")" = t ] && break; sleep 2
done
[ "$(sql "$NS" "SELECT coalesce(last_archived_wal, '') >= '$wal' FROM pg_stat_archiver")" = t ] || { echo "the log with the marker ($wal) was not archived"; exit 1; }
echo "ok: marker $marker written after the base backup, its log $wal archived"
declare -A live
for table in documents document_chunks briefings briefing_artifacts audit_log; do live[$table]=$(sql "$NS" "SELECT count(*) FROM $table"); done

# A second install, as on a replacement cluster: its database is rebuilt from the bucket and nothing else.
kubectl create namespace "$DR" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
k get secret "${S3_SECRET:-ibn-sina-s3}" -o json | jq 'del(.metadata | .namespace, .uid, .resourceVersion, .creationTimestamp, .ownerReferences, .managedFields)' | kd apply -f - >/dev/null
IBN_SINA_NAMESPACE="$DR" scripts/k8s-dev-secrets.sh >/dev/null
# shellcheck disable=SC2086
helm install "$REL" deploy/helm/ibn-sina -n "$DR" -f deploy/helm/ibn-sina/values-replicated-db.yaml \
  --set replicatedPostgresql.instances=1 --set replicatedPostgresql.restore.enabled=true \
  --set "replicatedPostgresql.restore.serverName=$PG" --set "replicatedPostgresql.objectStore.serverName=$PG-dr" \
  --set autoscaling.minReplicas=1 --set podDisruptionBudget.enabled=false ${DR_HELM_ARGS:-} >/dev/null
started=$SECONDS
kd wait --for=condition=Ready "clusters.postgresql.cnpg.io/$PG" --timeout=900s || {
  kd get pods,jobs -o wide; kd get "clusters.postgresql.cnpg.io/$PG" -o yaml | sed -n '/^status:/,$p' | head -60
  kd logs -l cnpg.io/cluster="$PG" --all-containers --tail 80 --prefix || true; echo "the database was not rebuilt"; exit 1; }
echo "ok: database rebuilt from the bucket in $((SECONDS - started))s"
[ "$(sql "$DR" "SELECT count(*) FROM dr_drill WHERE marker='$marker'")" = 1 ] || { echo "the marker row is missing: the archived logs were not replayed"; exit 1; }
echo "ok: the marker row is there (replayed from the archived logs after the base backup)"
for table in documents document_chunks briefings briefing_artifacts audit_log; do
  got=$(sql "$DR" "SELECT count(*) FROM $table")
  [ "$got" = "${live[$table]}" ] || { echo "$table: ${live[$table]} rows live, $got rebuilt"; exit 1; }
  echo "ok: $table has $got rows, as live"
done
[ "${live[documents]}" -gt 0 ] || { echo "the source had no documents to check"; exit 1; }
kd rollout status "deployment/$REL-api" --timeout=420s
kd exec "deploy/$REL-api" -- ibn-sina audit verify | tee /tmp/dr-audit.json
grep -q '"ok": true' /tmp/dr-audit.json
echo "ok: the rebuilt install's API is up and its audit chain verifies"
for _ in $(seq 1 60); do [ "$(archiving "$DR")" = True ] && break; sleep 5; done
[ "$(archiving "$DR")" = True ] || { echo "the rebuilt database is not archiving its own logs"; exit 1; }
echo "ok: the rebuilt database archives its own logs as $PG-dr"

helm uninstall "$REL" -n "$DR" >/dev/null
kubectl delete namespace "$DR" --wait=false >/dev/null
sql "$NS" "DROP TABLE dr_drill" >/dev/null
k delete "backups.postgresql.cnpg.io/$backup" >/dev/null
echo "object storage drill: all checks passed"

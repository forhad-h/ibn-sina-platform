#!/usr/bin/env bash
# Database failover drill for the Helm chart with replicatedPostgresql on (CloudNativePG; CI: kind with three
# workers, deploy/kind/multi-node.yaml). Checks the database runs as one primary and standbys on different machines
# with a synchronous standby, writes a marker row, then crashes the primary while analysts keep asking questions.
# Checks a standby is promoted within FAILOVER_MAX_SECONDS, the marker row survived (no committed write lost), most
# requests succeed across the failover, every request succeeds afterwards, and the old primary rejoins as a standby.
#   IBN_SINA_NAMESPACE (ibn-sina)  IBN_SINA_RELEASE (ibn-sina)
#   FAILOVER_MAX_SECONDS (120)  FAILOVER_MIN_SUCCESS (0.9: share of requests that must succeed across the failover)
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
PG="$REL-pg"
k() { kubectl -n "$NS" "$@"; }
primary() { k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.currentPrimary}'; }
sql() {  # sql POD QUERY: as the database superuser over the pod's local socket, in the app database
  k exec "$1" -c postgres -- psql -U postgres -d "$db" -tA -v ON_ERROR_STOP=1 -c "$2"
}
load_job() {  # load_job NAME SECONDS MIN_SUCCESS
  k apply -f - >/dev/null <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  name: $1
spec:
  backoffLimit: 0
  template:
    metadata:
      labels: {app.kubernetes.io/component: load-test, app.kubernetes.io/instance: $REL}
    spec:
      restartPolicy: Never
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: load
          image: $image
          imagePullPolicy: IfNotPresent
          command: ["ibn-sina", "loadtest", "--url", "http://$REL-api", "--users", "10", "--duration", "$2",
                    "--ramp", "5", "--think", "0.5", "--timeout", "10", "--min-success", "$3"]
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}}
          volumeMounts: [{name: tmp, mountPath: /tmp}]
      volumes: [{name: tmp, emptyDir: {}}]
YAML
}

k wait --for=condition=Ready "clusters.postgresql.cnpg.io/$PG" --timeout=600s
instances=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.spec.instances}')
db=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.spec.bootstrap.initdb.database}')
old=$(primary)
mapfile -t pods < <(k get pods -l "cnpg.io/cluster=$PG" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
nodes=$(k get pods -l "cnpg.io/cluster=$PG" -o jsonpath='{range .items[*]}{.spec.nodeName}{"\n"}{end}' | sort -u | wc -l)
[ "${#pods[@]}" -eq "$instances" ] || { echo "${#pods[@]} database pods, expected $instances"; exit 1; }
[ "$nodes" -eq "$instances" ] || { k get pods -l "cnpg.io/cluster=$PG" -o wide; echo "database instances share machines"; exit 1; }
echo "ok: $instances database instances on $nodes machines, primary $old"
sync=$(sql "$old" "SELECT count(*) FROM pg_stat_replication WHERE sync_state IN ('sync','quorum')")
[ "$sync" -ge 1 ] || { sql "$old" "SELECT application_name, state, sync_state FROM pg_stat_replication"; echo "no synchronous standby"; exit 1; }
echo "ok: $sync standbys in synchronous replication (a commit waits for one)"
[ "$(sql "$old" "SELECT count(*) FROM pg_extension WHERE extname='vector'")" = 1 ] || { echo "pgvector is not installed"; exit 1; }

marker="failover-$(date +%s)"
sql "$old" "CREATE TABLE IF NOT EXISTS failover_drill (marker text PRIMARY KEY); INSERT INTO failover_drill VALUES ('$marker')" >/dev/null
echo "wrote marker $marker on the primary"

image=$(k get deployment "$REL-api" -o jsonpath='{.spec.template.spec.containers[0].image}')
job="$REL-failover-load-$(date +%s)"
load_job "$job" 150 "${FAILOVER_MIN_SUCCESS:-0.9}"
sleep 30
crash_at=$SECONDS
k delete pod "$old" --grace-period=0 --force >/dev/null 2>&1
echo "crashed the primary $old"

new=""
while [ $((SECONDS - crash_at)) -lt "${FAILOVER_MAX_SECONDS:-120}" ]; do
  p=$(primary)
  if [ -n "$p" ] && [ "$p" != "$old" ] && \
     [ "$(k exec "$p" -c postgres -- psql -U postgres -tAc 'SELECT pg_is_in_recovery()' 2>/dev/null)" = f ]; then
    new=$p; break
  fi
  sleep 2
done
[ -n "$new" ] || { k get pods -l "cnpg.io/cluster=$PG" -o wide; k get "clusters.postgresql.cnpg.io/$PG" -o yaml | sed -n '/^status:/,$p' | head -40; echo "no standby promoted within ${FAILOVER_MAX_SECONDS:-120}s"; exit 1; }
echo "ok: $new promoted to primary $((SECONDS - crash_at))s after the crash"
[ "$(sql "$new" "SELECT count(*) FROM failover_drill WHERE marker='$marker'")" = 1 ] || { echo "the marker row was lost in the failover"; exit 1; }
echo "ok: the marker row survived (no committed write lost)"

k wait --for=condition=complete "job/$job" --timeout=300s || { k logs "job/$job" --tail 30; echo "too many requests failed during the failover"; exit 1; }
k logs "job/$job" | sed -n '1,3p'
echo "ok: analysts' requests kept succeeding through the failover (at least ${FAILOVER_MIN_SUCCESS:-0.9} of them)"
after="$REL-after-failover-$(date +%s)"
load_job "$after" 45 1.0
k wait --for=condition=complete "job/$after" --timeout=180s || { k logs "job/$after" --tail 30; echo "requests still failing after the failover"; exit 1; }
k logs "job/$after" | sed -n '2p'
echo "ok: every request succeeds on the new primary"
k delete job "$job" "$after" --wait=false >/dev/null

k wait --for=condition=Ready "clusters.postgresql.cnpg.io/$PG" --timeout=600s
ready=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.readyInstances}')
[ "$ready" -eq "$instances" ] || { echo "only $ready of $instances instances ready after the failover"; exit 1; }
[ "$(sql "$old" "SELECT pg_is_in_recovery()")" = t ] || { echo "the old primary did not rejoin as a standby"; exit 1; }
echo "ok: $old rejoined as a standby; $ready of $instances instances ready"
sql "$new" "DROP TABLE failover_drill" >/dev/null
echo "database failover drill: all checks passed"

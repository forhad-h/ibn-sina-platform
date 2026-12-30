#!/usr/bin/env bash
# Machine loss drill for the replicated database (replicatedPostgresql, CloudNativePG; CI: kind with three workers).
# Where scripts/k8s_db_failover_drill.sh crashes the primary's pod, this switches off the whole machine it runs on
# (stops its kind container, as a power or network loss would) while analysts keep asking from another machine.
# Checks a standby is promoted within DB_LOSS_MAX_SECONDS (Kubernetes first has to notice the machine is gone), a
# marker row written just before survives, every request succeeds once it has failed over with the machine still
# off, and that the machine comes back and its instance rejoins as a standby.
#   IBN_SINA_NAMESPACE (ibn-sina)  IBN_SINA_RELEASE (ibn-sina)
#   DB_LOSS_MAX_SECONDS (240)  DB_LOSS_MIN_SUCCESS (0.5: share of requests that must succeed across the whole loss)
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
PG="$REL-pg"
k() { kubectl -n "$NS" "$@"; }
primary() { k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.currentPrimary}'; }
sql() { k exec "$1" -c postgres -- psql -U postgres -d "$db" -tA -v ON_ERROR_STOP=1 -c "$2"; }
load_job() {  # load_job NAME SECONDS MIN_SUCCESS: analysts asking from a machine that stays on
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
      nodeName: $load_node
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
k rollout status "deployment/$REL-api" --timeout=300s
instances=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.spec.instances}')
db=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.spec.bootstrap.initdb.database}')
old=$(primary)
lost=$(k get pod "$old" -o jsonpath='{.spec.nodeName}')
load_node=$(k get pods -l "cnpg.io/cluster=$PG" -o json | jq -r --arg n "$lost" \
  '[.items[] | select(.spec.nodeName != $n) | .spec.nodeName][0]')
echo "losing $lost (database primary $old); analysts ask from $load_node"

marker="machine-loss-$(date +%s)"
sql "$old" "CREATE TABLE IF NOT EXISTS failover_drill (marker text PRIMARY KEY); INSERT INTO failover_drill VALUES ('$marker')" >/dev/null
echo "wrote marker $marker on the primary"

image=$(k get deployment "$REL-api" -o jsonpath='{.spec.template.spec.containers[0].image}')
job="$REL-machine-loss-load-$(date +%s)"
load_job "$job" 300 "${DB_LOSS_MIN_SUCCESS:-0.5}"
sleep 30
off_at=$SECONDS
docker stop "$lost" >/dev/null
echo "machine $lost switched off"

new=""
while [ $((SECONDS - off_at)) -lt "${DB_LOSS_MAX_SECONDS:-240}" ]; do
  p=$(primary)
  if [ -n "$p" ] && [ "$p" != "$old" ] && \
     [ "$(k exec "$p" -c postgres -- psql -U postgres -tAc 'SELECT pg_is_in_recovery()' 2>/dev/null)" = f ]; then
    new=$p; break
  fi
  sleep 3
done
[ -n "$new" ] || { k get pods -l "cnpg.io/cluster=$PG" -o wide; k get "clusters.postgresql.cnpg.io/$PG" -o yaml | sed -n '/^status:/,$p' | head -40; echo "no standby promoted within ${DB_LOSS_MAX_SECONDS:-240}s of losing the machine"; exit 1; }
promoted=$((SECONDS - off_at))
echo "ok: $new promoted to primary ${promoted}s after the machine went off"
[ "$(sql "$new" "SELECT count(*) FROM failover_drill WHERE marker='$marker'")" = 1 ] || { echo "the marker row was lost"; exit 1; }
echo "ok: the marker row survived (no committed write lost)"

k wait --for=condition=complete "job/$job" --timeout=420s || { k logs "job/$job" --tail 30; echo "too many requests failed while the machine was off"; exit 1; }
k logs "job/$job" | sed -n '1,3p'
echo "ok: at least ${DB_LOSS_MIN_SUCCESS:-0.5} of the analysts' requests succeeded across the loss (the database was away ${promoted}s)"
# API replicas on the lost machine are replaced after nodeFailure.tolerationSeconds; wait for them before the last load
tolerate=$(k get deployment "$REL-api" -o json | jq -r '[.spec.template.spec.tolerations[]? | select(.key=="node.kubernetes.io/unreachable") | .tolerationSeconds][0] // 300')
for _ in $(seq 1 $(((tolerate + 240) / 10))); do
  bad=$(k get pods -l app.kubernetes.io/name=ibn-sina-api -o json | jq --arg n "$lost" '[.items[] | select(.metadata.deletionTimestamp == null and .spec.nodeName == $n)] | length')
  [ "$bad" = 0 ] && break; sleep 10
done
k rollout status "deployment/$REL-api" --timeout=300s
after="$REL-after-machine-loss-$(date +%s)"
load_job "$after" 45 1.0
k wait --for=condition=complete "job/$after" --timeout=180s || { k logs "job/$after" --tail 30; echo "requests still failing with the machine off"; exit 1; }
k logs "job/$after" | sed -n '2p'
echo "ok: every request succeeds on the new primary with $lost still off"
k delete job "$job" "$after" --wait=false >/dev/null

docker start "$lost" >/dev/null
kubectl wait --for=condition=Ready "node/$lost" --timeout=300s
k wait --for=condition=Ready "clusters.postgresql.cnpg.io/$PG" --timeout=600s
for _ in $(seq 1 60); do
  ready=$(k get "clusters.postgresql.cnpg.io/$PG" -o jsonpath='{.status.readyInstances}')
  [ "$ready" = "$instances" ] && break; sleep 5
done
[ "$ready" = "$instances" ] || { echo "only $ready of $instances instances ready after the machine came back"; exit 1; }
[ "$(sql "$old" "SELECT pg_is_in_recovery()")" = t ] || { echo "the old primary did not rejoin as a standby"; exit 1; }
echo "ok: $lost back on, $old rejoined as a standby; $ready of $instances instances ready"
sql "$new" "DROP TABLE failover_drill" >/dev/null
echo "database machine loss drill: all checks passed"

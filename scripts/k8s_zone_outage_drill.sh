#!/usr/bin/env bash
# Zone outage drill for the Helm chart on kind (CI: three workers in two zones, deploy/kind/multi-node.yaml). Picks a
# zone that runs an API replica but not the database, and while analysts keep asking questions from a pod on the
# database's machine, switches off every machine in that zone (stops its kind container, as a power or network loss
# would). Checks that most requests still succeed while Kubernetes notices, that lost replicas are replaced in the
# surviving zone within the chart's nodeFailure.tolerationSeconds plus start-up, that every request succeeds once it
# has recovered, and finally switches the zone back on.
#   IBN_SINA_NAMESPACE (ibn-sina)  IBN_SINA_RELEASE (ibn-sina)  KIND_CLUSTER (ibn-sina)
#   OUTAGE_MIN_SUCCESS (0.9: the share of requests that must succeed across the whole outage)
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
k() { kubectl -n "$NS" "$@"; }
zone_of() { kubectl get node "$1" -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}'; }
live_api() {  # "pod node" for running API pods that aren't shutting down
  k get pods -l app.kubernetes.io/name=ibn-sina-api -o json | jq -r '.items[]
    | select(.metadata.deletionTimestamp == null and .status.phase == "Running") | "\(.metadata.name) \(.spec.nodeName)"'
}
load_job() {  # load_job NAME SECONDS MIN_SUCCESS: analysts asking from the database's machine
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
      nodeName: $db_node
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

db_node=$(k get pod "$REL-db-0" -o jsonpath='{.spec.nodeName}')
db_zone=$(zone_of "$db_node")
[ -n "$db_zone" ] || { echo "the machines have no zone labels"; exit 1; }
k rollout status "deployment/$REL-api" --timeout=300s
replicas=$(k get deployment "$REL-api" -o jsonpath='{.spec.replicas}')
outside() {  # the zone of an API replica outside the database's zone, if any
  while read -r pod node; do
    z=$(zone_of "$node"); [ "$z" != "$db_zone" ] && { echo "$z"; return 0; }
  done < <(live_api)
  return 0  # none: without this the loop's last failed test ends the script (set -e) inside target=$(outside)
}
target=$(outside)
if [ -z "$target" ]; then
  # Zone spread is a preference (ScheduleAnyway), so after earlier drills every replica can sit in the database's
  # zone. Move one out: keep the database's zone closed to new pods while one of its replicas is replaced.
  echo "every API replica is in the database's zone ($db_zone); moving one to another zone"
  mapfile -t dbz < <(kubectl get nodes -l "topology.kubernetes.io/zone=$db_zone" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
  kubectl cordon "${dbz[@]}" >/dev/null
  k delete pod "$(live_api | head -n 1 | cut -d' ' -f1)" --wait=false >/dev/null
  sleep 5
  k rollout status "deployment/$REL-api" --timeout=300s || true
  kubectl uncordon "${dbz[@]}" >/dev/null
  k rollout status "deployment/$REL-api" --timeout=300s
  target=$(outside)
fi
[ -n "$target" ] || { live_api; echo "no API replica outside the database's zone ($db_zone) to lose"; exit 1; }
mapfile -t down < <(kubectl get nodes -l "topology.kubernetes.io/zone=$target" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
tolerate=$(k get deployment "$REL-api" -o json | jq -r '[.spec.template.spec.tolerations[]? | select(.key=="node.kubernetes.io/unreachable") | .tolerationSeconds][0] // 300')
echo "losing zone $target (${down[*]}); database in $db_zone on $db_node; API replicas wait ${tolerate}s on a lost machine"
live_api

image=$(k get deployment "$REL-api" -o jsonpath='{.spec.template.spec.containers[0].image}')
job="$REL-outage-load-$(date +%s)"
load_job "$job" 300 "${OUTAGE_MIN_SUCCESS:-0.9}"
sleep 30
off_at=$SECONDS
for n in "${down[@]}"; do docker stop "$n" >/dev/null; done
echo "zone $target switched off"

recovered=""
while [ $((SECONDS - off_at)) -lt $((tolerate + 240)) ]; do
  ready_outside=0
  while read -r pod node; do
    [ -n "$pod" ] || continue
    [ "$(zone_of "$node")" != "$target" ] && \
      [ "$(k get pod "$pod" -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}')" = True ] && ready_outside=$((ready_outside + 1))
  done < <(live_api)
  echo "$((SECONDS - off_at))s: $ready_outside of $replicas replicas ready outside zone $target"
  [ "$ready_outside" -ge "$replicas" ] && { recovered=$((SECONDS - off_at)); break; }
  sleep 15
done
[ -n "$recovered" ] || { k get pods -o wide; echo "the lost replicas were not replaced in time"; exit 1; }
echo "ok: all $replicas replicas ready outside zone $target ${recovered}s after it went down"

k wait --for=condition=complete "job/$job" --timeout=420s || { k logs "job/$job" --tail 30; echo "too many requests failed during the outage"; exit 1; }
k logs "job/$job" | sed -n '1,3p'
echo "ok: analysts' requests kept succeeding through the outage (at least ${OUTAGE_MIN_SUCCESS:-0.9} of them)"
after="$REL-after-outage-$(date +%s)"
load_job "$after" 45 1.0
k wait --for=condition=complete "job/$after" --timeout=180s || { k logs "job/$after" --tail 30; echo "requests still failing after recovery"; exit 1; }
k logs "job/$after" | sed -n '2p'
echo "ok: every request succeeds once the API has recovered, with zone $target still down"
k delete job "$job" "$after" --wait=false >/dev/null

for n in "${down[@]}"; do docker start "$n" >/dev/null; done
kubectl wait --for=condition=Ready "${down[@]/#/node/}" --timeout=300s
echo "ok: zone $target back on"
echo "zone outage drill: all checks passed"

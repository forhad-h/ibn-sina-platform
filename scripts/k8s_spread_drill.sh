#!/usr/bin/env bash
# Spread and drain drill for the Helm chart on a cluster with several worker machines (CI: kind with two workers,
# deploy/kind/multi-node.yaml): checks the API's replicas run on different machines, then empties (drains) a machine
# that runs an API replica but not the database while analysts keep asking questions from a pod on the other
# machine, and checks the PodDisruptionBudget kept the API up, nearly every request succeeded, the evicted replica
# came back ready elsewhere, and the API spreads out again once the machine returns. Where the machines carry
# zone labels (topology.kubernetes.io/zone; CI's cluster has two zones), it also checks the replicas span the zones,
# before the drain and after the machine returns.
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
k() { kubectl -n "$NS" "$@"; }
api_nodes() {  # machines of running API pods, leaving out pods on their way out (a restart's old ones)
  k get pods -l app.kubernetes.io/name=ibn-sina-api -o json \
    | jq -r '.items[] | select(.metadata.deletionTimestamp == null and .status.phase == "Running") | .spec.nodeName' \
    | sort
}

workers=$(kubectl get nodes --no-headers -l '!node-role.kubernetes.io/control-plane' | wc -l)
[ "$workers" -ge 2 ] || { echo "needs at least two worker machines, found $workers"; exit 1; }
k rollout status "deployment/$REL-api" --timeout=300s
replicas=$(k get deployment "$REL-api" -o jsonpath='{.spec.replicas}')
for _ in $(seq 1 30); do [ "$(api_nodes | wc -l)" = "$replicas" ] && break; sleep 3; done
nodes=$(api_nodes); distinct=$(echo "$nodes" | sort -u | wc -l)
echo "API replicas on: $(echo "$nodes" | tr '\n' ' ')"
k get pods -l app.kubernetes.io/name=ibn-sina-api -o wide
[ "$distinct" -ge 2 ] || { echo "all $replicas API replicas run on one machine"; exit 1; }
echo "ok: $replicas API replicas spread over $distinct machines"
zones_of() {  # the zones of the machines given on stdin
  while read -r n; do kubectl get node "$n" -o jsonpath='{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}'; done
}
cluster_zones=$(kubectl get nodes -l '!node-role.kubernetes.io/control-plane' \
  -o jsonpath='{range .items[*]}{.metadata.labels.topology\.kubernetes\.io/zone}{"\n"}{end}' | sed '/^$/d' | sort -u | wc -l)
check_zones() {
  [ "$cluster_zones" -ge 2 ] || return 0
  local used; used=$(api_nodes | zones_of | sed '/^$/d' | sort -u | wc -l)
  [ "$used" -ge 2 ] || { echo "$1: every API replica is in one zone ($(api_nodes | zones_of | sort -u | tr '\n' ' '))"; exit 1; }
  echo "ok: $1: API replicas span $used of $cluster_zones zones"
}
check_zones "after install"

db_node=$(k get pod "$REL-db-0" -o jsonpath='{.spec.nodeName}')
target=$(echo "$nodes" | grep -vx "$db_node" | head -n 1)
[ -n "$target" ] || { echo "every API replica shares the database's machine"; exit 1; }
echo "draining $target (database on $db_node)"

image=$(k get deployment "$REL-api" -o jsonpath='{.spec.template.spec.containers[0].image}')
job="$REL-drain-load-$(date +%s)"
k apply -f - >/dev/null <<YAML
apiVersion: batch/v1
kind: Job
metadata:
  name: $job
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
          command: ["ibn-sina", "loadtest", "--url", "http://$REL-api", "--users", "10", "--duration", "120",
                    "--ramp", "5", "--think", "0.5", "--output", "/tmp/loadtest.json", "--min-success", "0.99"]
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}}
          volumeMounts: [{name: tmp, mountPath: /tmp}]
      volumes: [{name: tmp, emptyDir: {}}]
YAML
sleep 25   # let the analysts get going before the machine is emptied
kubectl drain "$target" --ignore-daemonsets --delete-emptydir-data --timeout=300s
echo "ok: $target drained (the PodDisruptionBudget allowed the eviction)"
k rollout status "deployment/$REL-api" --timeout=300s
ready=$(k get deployment "$REL-api" -o jsonpath='{.status.readyReplicas}')
after=$(api_nodes)
echo "$after" | grep -qx "$target" && { echo "an API replica still runs on the drained machine"; exit 1; }
[ "$ready" -ge "$replicas" ] || { echo "only $ready of $replicas API replicas ready after the drain"; exit 1; }
echo "ok: all $ready API replicas ready again, none on $target"

k wait --for=condition=complete "job/$job" --timeout=240s || { k logs "job/$job" --tail 30; echo "requests failed during the drain"; exit 1; }
k logs "job/$job" | sed -n '1,3p'
echo "ok: analysts' requests kept succeeding while $target was emptied"
k delete job "$job" --wait=false >/dev/null

kubectl uncordon "$target"
k rollout restart "deployment/$REL-api"
k rollout status "deployment/$REL-api" --timeout=300s
distinct=$(api_nodes | sort -u | wc -l)
[ "$distinct" -ge 2 ] || { echo "after $target returned, the API did not spread out again"; exit 1; }
check_zones "after the machine returned"
echo "ok: $target back in service and the API spread over $distinct machines again"
echo "spread and drain drill: all checks passed"

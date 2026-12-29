#!/usr/bin/env bash
# Autoscaling drill for the Helm chart (CI runs it on kind after the other Helm checks): installs metrics-server,
# waits until the API's HorizontalPodAutoscaler can read CPU, then runs Ibn Sina's own load test from inside the
# cluster against the Service and checks that the autoscaler adds API replicas above its minimum, that the new
# replicas become ready and take traffic, and that the analysts' requests kept succeeding while it scaled. Then,
# with the load gone, it waits out the scale-down window (five minutes in the chart) and checks the autoscaler
# returns to its minimum and the API still answers.
#   IBN_SINA_NAMESPACE (ibn-sina)  IBN_SINA_RELEASE (ibn-sina)  AUTOSCALE_USERS (120)  AUTOSCALE_SECONDS (240)
#   AUTOSCALE_SCALE_DOWN (1; 0 skips the scale-down check)
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
USERS="${AUTOSCALE_USERS:-120}"
SECONDS_AT_LOAD="${AUTOSCALE_SECONDS:-240}"
METRICS_SERVER="https://github.com/kubernetes-sigs/metrics-server/releases/download/v0.7.2/components.yaml"
k() { kubectl -n "$NS" "$@"; }
hpa="$REL-api"; deploy="$REL-api"

if ! kubectl -n kube-system get deployment metrics-server >/dev/null 2>&1; then
  kubectl apply -f "$METRICS_SERVER" >/dev/null
  # kind's kubelets use self-signed certificates
  kubectl -n kube-system patch deployment metrics-server --type=json \
    -p '[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]' >/dev/null
fi
kubectl -n kube-system rollout status deployment/metrics-server --timeout=180s
for _ in $(seq 1 60); do
  cpu=$(k get hpa "$hpa" -o jsonpath='{.status.currentMetrics[0].resource.current.averageUtilization}' 2>/dev/null || true)
  [ -n "$cpu" ] && break; sleep 5
done
[ -n "$cpu" ] || { k describe hpa "$hpa"; echo "the autoscaler never read the API's CPU"; exit 1; }
min=$(k get hpa "$hpa" -o jsonpath='{.spec.minReplicas}')
max=$(k get hpa "$hpa" -o jsonpath='{.spec.maxReplicas}')
before=$(k get deployment "$deploy" -o jsonpath='{.status.readyReplicas}')
echo "ok: the autoscaler reads CPU (${cpu}% of requests at rest); $before ready replicas, allowed $min to $max"

image=$(k get deployment "$deploy" -o jsonpath='{.spec.template.spec.containers[0].image}')
job="$REL-autoscale-load-$(date +%s)"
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
      automountServiceAccountToken: false
      securityContext: {runAsNonRoot: true, runAsUser: 1000, runAsGroup: 1000, seccompProfile: {type: RuntimeDefault}}
      containers:
        - name: load
          image: $image
          imagePullPolicy: IfNotPresent
          command: ["ibn-sina", "loadtest", "--url", "http://$REL-api", "--users", "$USERS",
                    "--duration", "$SECONDS_AT_LOAD", "--ramp", "20", "--think", "1", "--processes", "2",
                    "--output", "/tmp/loadtest.json", "--min-success", "0.99"]
          securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}}
          volumeMounts: [{name: tmp, mountPath: /tmp}]
      volumes: [{name: tmp, emptyDir: {}}]
YAML
echo "load test started: $USERS analysts for ${SECONDS_AT_LOAD}s against the Service"

peak_desired=0; peak_ready=0; timeline=""
deadline=$((SECONDS + SECONDS_AT_LOAD + 180))
while [ "$SECONDS" -lt "$deadline" ]; do
  desired=$(k get hpa "$hpa" -o jsonpath='{.status.desiredReplicas}')
  ready=$(k get deployment "$deploy" -o jsonpath='{.status.readyReplicas}')
  util=$(k get hpa "$hpa" -o jsonpath='{.status.currentMetrics[0].resource.current.averageUtilization}')
  timeline+="$(date -u +%H:%M:%S) cpu=${util}% desired=${desired} ready=${ready}"$'\n'
  [ "${desired:-0}" -gt "$peak_desired" ] && peak_desired=$desired
  [ "${ready:-0}" -gt "$peak_ready" ] && peak_ready=$ready
  done_or_failed=$(k get job "$job" -o jsonpath='{.status.succeeded}{.status.failed}')
  [ -n "$done_or_failed" ] && break
  sleep 10
done
printf '%s' "$timeline"
k wait --for=condition=complete "job/$job" --timeout=120s || { k logs "job/$job" --tail 40; echo "the load test failed"; exit 1; }
k logs "job/$job" | tail -n 12
k describe hpa "$hpa" | sed -n '/Events:/,$p'

[ "$peak_desired" -gt "$min" ] || { echo "the autoscaler never asked for more than $min replicas"; exit 1; }
echo "ok: under load the autoscaler asked for $peak_desired replicas (minimum $min)"
[ "$peak_ready" -gt "$before" ] || { echo "no added replica became ready ($peak_ready ready at most)"; exit 1; }
echo "ok: $peak_ready replicas were ready at the peak, up from $before"
mapfile -t pods < <(k get pods -l app.kubernetes.io/name=ibn-sina-api --field-selector=status.phase=Running \
  -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
served=0
for p in "${pods[@]}"; do
  n=$(k logs "$p" --since=10m 2>/dev/null | grep -c '"POST /api/chat' || true)
  [ "$n" -gt 0 ] && served=$((served + 1))
done
echo "ok: $served of ${#pods[@]} running replicas answered questions during the test"
[ "$served" -gt "$before" ] || { echo "the added replicas took no traffic"; exit 1; }
k delete job "$job" --wait=false >/dev/null

if [ "${AUTOSCALE_SCALE_DOWN:-1}" = 1 ]; then
  window=$(k get hpa "$hpa" -o jsonpath='{.spec.behavior.scaleDown.stabilizationWindowSeconds}')
  echo "load gone: waiting for the autoscaler to return to $min replicas (scale-down window ${window:-300}s)"
  quiet_from=$SECONDS; back=""
  deadline=$((SECONDS + ${window:-300} + 300))
  while [ "$SECONDS" -lt "$deadline" ]; do
    desired=$(k get hpa "$hpa" -o jsonpath='{.status.desiredReplicas}')
    ready=$(k get deployment "$deploy" -o jsonpath='{.status.readyReplicas}')
    util=$(k get hpa "$hpa" -o jsonpath='{.status.currentMetrics[0].resource.current.averageUtilization}')
    echo "$(date -u +%H:%M:%S) cpu=${util}% desired=${desired} ready=${ready}"
    if [ "$desired" = "$min" ] && [ "$ready" = "$min" ]; then back=$((SECONDS - quiet_from)); break; fi
    sleep 30
  done
  [ -n "$back" ] || { k describe hpa "$hpa" | sed -n '/Events:/,$p'; echo "the autoscaler did not return to $min replicas"; exit 1; }
  [ "$back" -ge "$(( ${window:-300} - 60 ))" ] || { echo "it scaled down after ${back}s, before the ${window}s window"; exit 1; }
  echo "ok: back to $min replicas ${back}s after the load ended (window ${window:-300}s)"
  k exec "deploy/$deploy" -- python -c "import urllib.request; assert b'ready' in urllib.request.urlopen('http://127.0.0.1:8000/api/ready').read()"
  k describe hpa "$hpa" | sed -n '/Events:/,$p' | tail -n 3
  echo "ok: the API still answers after scaling down"
fi
echo "autoscaling drill: all checks passed"

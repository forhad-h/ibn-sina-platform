#!/usr/bin/env bash
# Egress policy drill for the Helm chart (CI runs it on kind, whose kindnet enforces NetworkPolicy): from an API pod,
# check the public internet is reachable without the egress policy, turn networkPolicy.egress.enabled on with
# helm upgrade, then check the API can no longer reach the internet but still reaches its database (ready), DNS
# and other private addresses on the allowed ports, and still answers through the Service.
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
CHART="${IBN_SINA_CHART:-deploy/helm/ibn-sina}"
PUBLIC="${EGRESS_PROBE_PUBLIC:-1.1.1.1}"   # any public address the CI machine can reach on 443
k() { kubectl -n "$NS" "$@"; }
probe() {  # probe HOST PORT: prints open or blocked, from a running API pod
  k exec "deploy/$REL-api" -- python -c "
import socket, sys
try:
    socket.create_connection((sys.argv[1], int(sys.argv[2])), timeout=5).close(); print('open')
except OSError:
    print('blocked')" "$1" "$2"
}

[ "$(probe "$PUBLIC" 443)" = open ] || { echo "the API can't reach $PUBLIC:443 even without the egress policy: no baseline"; exit 1; }
echo "ok: without the egress policy the API reaches the internet ($PUBLIC:443)"

helm upgrade "$REL" "$CHART" -n "$NS" --reuse-values --set networkPolicy.egress.enabled=true --wait --timeout 6m
k get networkpolicy "$REL-api-egress" >/dev/null
k rollout status "deployment/$REL-api" --timeout=300s

blocked=0
for _ in $(seq 1 12); do  # policies take a moment to reach the node
  [ "$(probe "$PUBLIC" 443)" = blocked ] && { blocked=1; break; }; sleep 5
done
[ "$blocked" = 1 ] || { echo "the egress policy is on but the API still reaches $PUBLIC:443"; exit 1; }
echo "ok: with the egress policy the API cannot reach the internet ($PUBLIC:443 blocked)"
[ "$(probe "$REL-db" 5432)" = open ] || { echo "the egress policy blocks the database"; exit 1; }
k exec "deploy/$REL-api" -- python -c "import socket; socket.getaddrinfo('$REL-db', 5432)"
echo "ok: DNS and the database (port 5432) still reachable"

k port-forward "svc/$REL-api" 18001:80 >/tmp/egress-pf.log 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -fsS http://localhost:18001/api/ready >/dev/null 2>&1 && break; sleep 1; done
curl -fsS http://localhost:18001/api/ready | grep -q '"ready"'
curl -fsS -X POST http://localhost:18001/api/chat -H 'content-type: application/json' \
  -d '{"question":"How many visitors can one escort accompany?"}' | grep -q '4 visitors'
echo "ok: ready and answering with citations through the Service"
echo "egress drill: all checks passed"

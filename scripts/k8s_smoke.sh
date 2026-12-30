#!/usr/bin/env bash
# End-to-end check of deploy/k8s/overlays/dev on a running cluster (CI uses kind): both API replicas ready behind
# the Service, the database reachable, sample documents ingested, a cited answer, and a signed briefing rendered by
# one replica that every replica serves and verifies (shared database storage and signing key).
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
k() { kubectl -n "$NS" "$@"; }

if k get statefulset/ibn-sina-db >/dev/null 2>&1; then
  k rollout status statefulset/ibn-sina-db --timeout=240s
elif k get clusters.postgresql.cnpg.io ibn-sina-pg >/dev/null 2>&1; then  # replicated Postgres (CloudNativePG)
  k wait --for=condition=Ready clusters.postgresql.cnpg.io/ibn-sina-pg --timeout=600s
fi
k rollout status deployment/ibn-sina-api --timeout=420s
ready=$(k get deployment ibn-sina-api -o jsonpath='{.status.readyReplicas}')
[ "$ready" -ge 2 ] || { echo "only $ready API replicas ready"; exit 1; }
echo "ok: $ready API replicas ready"

mapfile -t pods < <(k get pods -l app.kubernetes.io/name=ibn-sina-api -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
uid=$(k exec "${pods[0]}" -- id -u)
[ "$uid" = "1000" ] || { echo "the API runs as uid $uid"; exit 1; }
if k exec "${pods[0]}" -- touch /app/x 2>/dev/null; then echo "root filesystem is writable"; exit 1; fi
echo "ok: non-root (uid 1000), read-only root filesystem"

k port-forward svc/ibn-sina-api 18000:80 >/tmp/port-forward.log 2>&1 &
pf=$!
trap 'kill $pf 2>/dev/null || true' EXIT
for _ in $(seq 1 30); do curl -fsS http://localhost:18000/api/ready >/dev/null 2>&1 && break; sleep 1; done
curl -fsS http://localhost:18000/api/ready | grep -q '"ready"'
curl -fsS http://localhost:18000/api/health | tee /tmp/k8s-health.json | grep -q '"store":"postgres"'
echo "ok: ready and healthy through the Service"

k exec "${pods[0]}" -- ibn-sina ingest samples >/dev/null
curl -fsS -X POST http://localhost:18000/api/chat -H 'content-type: application/json' \
  -d '{"question":"How many visitors can one escort accompany?"}' | tee /tmp/k8s-chat.json | grep -q '4 visitors'
echo "ok: cited answer"

id=$(k exec "${pods[0]}" -- python -c '
import json, urllib.request
req = urllib.request.Request("http://127.0.0.1:8000/api/briefings", method="POST",
      data=json.dumps({"request": "Brief me on dark vessels in the strait"}).encode(),
      headers={"content-type": "application/json"})
print(json.load(urllib.request.urlopen(req, timeout=300))["id"])')
echo "briefing $id rendered by ${pods[0]}"
for pod in "${pods[@]}"; do
  k exec "$pod" -- python -c '
import json, sys, urllib.request, uuid
bid = sys.argv[1]
pdf = urllib.request.urlopen(f"http://127.0.0.1:8000/api/briefings/{bid}/file", timeout=60).read()
assert pdf[:5] == b"%PDF-", "not a PDF"
b = uuid.uuid4().hex
body = (f"--{b}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"b.pdf\"\r\n"
        f"Content-Type: application/pdf\r\n\r\n").encode() + pdf + f"\r\n--{b}--\r\n".encode()
req = urllib.request.Request("http://127.0.0.1:8000/api/briefings/verify", data=body, method="POST",
      headers={"content-type": f"multipart/form-data; boundary={b}"})
result = json.load(urllib.request.urlopen(req, timeout=60))
assert result["registered"] is True, result
sig = result["signature"]
assert sig.get("trusted") and sig.get("intact") and not sig.get("modified"), sig  # this replica trusts the signer
print("served and verified")' "$id"
  echo "ok: $pod serves and verifies briefing $id"
done

k rollout restart deployment/ibn-sina-api
k rollout status deployment/ibn-sina-api --timeout=420s
curl -fsS http://localhost:18000/api/ready >/dev/null 2>&1 || {
  kill $pf 2>/dev/null || true
  k port-forward svc/ibn-sina-api 18000:80 >/tmp/port-forward.log 2>&1 & pf=$!
  for _ in $(seq 1 30); do curl -fsS http://localhost:18000/api/ready >/dev/null 2>&1 && break; sleep 1; done
}
curl -fsS -X POST http://localhost:18000/api/chat -H 'content-type: application/json' \
  -d '{"question":"How many visitors can one escort accompany?"}' | grep -q '4 visitors'
echo "ok: rolling restart, documents still there"
echo "kubernetes smoke: all checks passed"

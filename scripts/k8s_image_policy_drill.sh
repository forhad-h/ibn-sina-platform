#!/usr/bin/env bash
# The admission policy that lets only Ibn Sina's own signed image run
# (deploy/helm/image-policy on Kyverno), on a kind cluster of its own with a
# registry on the kind network. In GitHub Actions (keyless signing needs the
# workflow's identity):
#   - a small image is pushed there, signed and its SBOM attested by this workflow
#     (scripts/image_sign.sh), and an unsigned copy pushed beside it;
#   - Kyverno and the policy are installed, covering that image's name;
#   - a pod with the signed image runs, pinned to the verified digest;
#   - a pod with the unsigned copy is refused;
#   - a pod with an image the policy doesn't cover (busybox, standing in for
#     Postgres, Keycloak and the rest) still runs.
#
#   kind create cluster --config deploy/kind/registry.yaml && scripts/k8s_image_policy_drill.sh
#
# Needs docker, kind, helm, kubectl and cosign, and GITHUB_REPOSITORY.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=${KIND_CLUSTER:-policy}
TAG=${TAG:-check}
KYVERNO_CHART_VERSION=${KYVERNO_CHART_VERSION:-3.9.2}
NS=policy-check
WORK=.tmp/image-policy
mkdir -p "$WORK"

fail() {
  echo "image policy kind: FAIL: $*" >&2
  kubectl -n kyverno get pods -o wide >&2 || true
  kubectl -n kyverno logs -l app.kubernetes.io/component=admission-controller --tail=40 >&2 || true
  kubectl get clusterpolicy ibn-sina-signed-images -o yaml 2>/dev/null | tail -20 >&2 || true
  exit 1
}
ok() { echo "image policy kind: ok: $*"; }
kubectl config use-context "kind-$CLUSTER" >/dev/null

# A registry on the kind network: the host pushes to it on localhost:5001, the
# node pulls from it (plain HTTP) and Kyverno reads signatures from it at its
# address there.
docker inspect kind-registry >/dev/null 2>&1 ||
  docker run -d --restart=always --name kind-registry --network kind -p 127.0.0.1:5001:5000 registry:2 >/dev/null
reg_ip=$(docker inspect kind-registry -f '{{with index .NetworkSettings.Networks "kind"}}{{.IPAddress}}{{end}}')
[[ -n "$reg_ip" ]] || fail "the registry has no address on the kind network"
REG="$reg_ip:5000"
docker exec "$CLUSTER-control-plane" sh -c "mkdir -p /etc/containerd/certs.d/$REG && printf '[host.\"http://$REG\"]\n  capabilities = [\"pull\", \"resolve\"]\n' > /etc/containerd/certs.d/$REG/hosts.toml"
ok "registry at $REG on the kind network"

# The image: small, with an SBOM, signed and attested by this workflow run.
printf 'FROM busybox:1.36\nCMD ["sleep", "3600"]\n' | docker build -q -t ibn-sina-check:ci - >/dev/null
mkdir -p .tmp/images
printf '{"bomFormat":"CycloneDX","specVersion":"1.5","version":1,"metadata":{"component":{"type":"container","name":"ibn-sina-check"}},"components":[]}\n' \
  >.tmp/images/ibn-sina-check.cdx.json
REGISTRY=localhost:5001 TAG=$TAG scripts/image_sign.sh ibn-sina-check:ci || fail "signing the check image"
digest=$(docker inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "localhost:5001/ibn-sina-check:$TAG" | grep -F 'localhost:5001/ibn-sina-check@' | head -1 | cut -d@ -f2)
[[ -n "$digest" ]] || fail "no digest for the signed image"

helm upgrade --install kyverno oci://ghcr.io/kyverno/charts/kyverno --version "$KYVERNO_CHART_VERSION" -n kyverno --create-namespace \
  --set admissionController.replicas=1 \
  --set admissionController.container.extraArgs.allowInsecureRegistry=true \
  --set backgroundController.enabled=false --set cleanupController.enabled=false --set reportsController.enabled=false \
  --wait --timeout 10m >/dev/null || fail "Kyverno did not become ready"
helm upgrade --install image-policy deploy/helm/image-policy \
  --set-json 'images=["*/ibn-sina-check*"]' --set "signer.subjectRegExp=^https://github\\.com/${GITHUB_REPOSITORY//./\\.}/\\.github/workflows/.+\$" \
  >/dev/null || fail "installing the policy"
kubectl wait clusterpolicy/ibn-sina-signed-images --for=condition=Ready --timeout=120s >/dev/null || fail "the policy did not become ready"
ok "Kyverno $KYVERNO_CHART_VERSION and the policy are ready"

kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
# The signed image by its tag: admitted, and pinned to the digest that was verified.
kubectl -n "$NS" run signed --image="$REG/ibn-sina-check:$TAG" --restart=Never >"$WORK/signed.txt" 2>&1 ||
  { cat "$WORK/signed.txt" >&2; fail "the signed image was refused"; }
image=$(kubectl -n "$NS" get pod signed -o jsonpath='{.spec.containers[0].image}')
[[ "$image" == *"@$digest" ]] || fail "the signed pod runs $image, not the verified digest $digest"
kubectl -n "$NS" wait pod/signed --for=condition=Ready --timeout=120s >/dev/null || fail "the signed pod did not start"
ok "the signed image runs, pinned to $digest"

if kubectl -n "$NS" run unsigned --image="$REG/ibn-sina-check:$TAG-unsigned" --restart=Never >"$WORK/unsigned.txt" 2>&1; then
  fail "a pod with the unsigned image was admitted"
fi
grep -q "ibn-sina-signed-images" "$WORK/unsigned.txt" || { cat "$WORK/unsigned.txt" >&2; fail "the unsigned pod was refused, but not by the policy"; }
ok "a pod with the unsigned image is refused by the policy"

kubectl -n "$NS" run outside --image=busybox:1.36 --restart=Never -- sleep 60 >/dev/null 2>&1 || fail "an image the policy doesn't cover was refused"
ok "an image outside the policy's names still runs"

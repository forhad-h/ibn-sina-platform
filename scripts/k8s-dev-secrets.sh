#!/usr/bin/env sh
# Creates the briefing signing key for the dev overlay (deploy/k8s/overlays/dev): a self-signed PKCS#12 that every
# API replica mounts, so any replica can verify a briefing another one signed. Development only: production uses
# your organisation's key (docs/kubernetes.md). Needs openssl and kubectl pointed at the cluster.
set -eu
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
PASSWORD="${IBN_SINA_BRIEFING_SIGNING_PASSWORD:-ibn-sina-dev}"  # matches overlays/dev
DIR="$(mktemp -d)"
trap 'rm -rf "$DIR"' EXIT
openssl req -x509 -newkey rsa:3072 -sha256 -days 3650 -nodes -subj "/CN=Ibn Sina development signer/O=Ibn Sina" \
  -keyout "$DIR/key.pem" -out "$DIR/cert.pem" 2>/dev/null
openssl pkcs12 -export -inkey "$DIR/key.pem" -in "$DIR/cert.pem" -name "Ibn Sina development signer" \
  -passout "pass:$PASSWORD" -out "$DIR/signer.p12"
kubectl create namespace "$NS" --dry-run=client -o yaml | kubectl apply -f -
kubectl -n "$NS" create secret generic ibn-sina-signing-key --from-file=signer.p12="$DIR/signer.p12" \
  --dry-run=client -o yaml | kubectl apply -f -
echo "signing key stored in secret $NS/ibn-sina-signing-key"

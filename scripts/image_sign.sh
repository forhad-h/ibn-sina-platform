#!/usr/bin/env bash
# Pushes the API image to a registry, signs it by digest and attests its SBOM
# with Sigstore's keyless signing (a short-lived certificate for the GitHub
# Actions workflow, no key to keep), then verifies both as a deploy would: the
# signature and the SBOM must come from this repository's workflows. CI runs it
# against a registry of its own on localhost, so it needs no account and no real
# registry; the public Fulcio and Rekor handle the certificate and the
# transparency log.
#
#   REGISTRY=localhost:5000 TAG=ci scripts/image_sign.sh ibn-sina-api:ci
#
# Needs docker and cosign, and in GitHub Actions `id-token: write` (keyless
# signing). The SBOM comes from scripts/image-scan.sh (.tmp/images/<name>.cdx.json).
set -euo pipefail
cd "$(dirname "$0")/.."

REGISTRY=${REGISTRY:?the registry to push to, e.g. localhost:5000 or ghcr.io/forhad-h}
TAG=${TAG:?the tag to push}
SBOMS=${OUT:-.tmp/images}
REPO=${GITHUB_REPOSITORY:?GITHUB_REPOSITORY, e.g. forhad-h/ibn-sina-platform}
# Who may have signed: this repository's workflows, signing through GitHub's OIDC.
IDENTITY="^https://github\\.com/${REPO//./\\.}/\\.github/workflows/"
ISSUER=https://token.actions.githubusercontent.com
[[ $# -gt 0 ]] || { echo "usage: $0 IMAGE..." >&2; exit 2; }

fail() { echo "image sign: FAIL: $*" >&2; exit 1; }
ok() { echo "image sign: ok: $*"; }

for image in "$@"; do
  name=$(basename "${image%%:*}")
  sbom="$SBOMS/$name.cdx.json"
  [[ -f "$sbom" ]] || fail "no SBOM for $image at $sbom (run scripts/image_scan.sh first)"
  target="$REGISTRY/$name:$TAG"
  docker tag "$image" "$target"
  docker push -q "$target" >/dev/null || fail "could not push $target"
  # Sign and attest the digest, never the tag: a tag can be moved to another image.
  digest=$(docker inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$target" | grep -F "$REGISTRY/$name@" | head -1)
  [[ -n "$digest" ]] || fail "no digest for $target after the push"
  cosign sign --yes "$digest" >/dev/null 2>&1 || cosign sign --yes "$digest" || fail "could not sign $digest"
  cosign attest --yes --type cyclonedx --predicate "$sbom" "$digest" >/dev/null 2>&1 ||
    cosign attest --yes --type cyclonedx --predicate "$sbom" "$digest" || fail "could not attest the SBOM to $digest"
  ok "$name pushed as $digest, signed, SBOM attested"

  # What a deploy checks: signed by this repository's workflows, with the SBOM.
  cosign verify --certificate-identity-regexp "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$digest" >/dev/null ||
    fail "the signature on $digest does not verify"
  cosign verify-attestation --type cyclonedx --certificate-identity-regexp "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$digest" >/dev/null ||
    fail "the SBOM attestation on $digest does not verify"
  # And a signature from anyone else is refused.
  if cosign verify --certificate-identity-regexp '^https://github\.com/someone-else/' --certificate-oidc-issuer "$ISSUER" "$digest" >/dev/null 2>&1; then
    fail "$digest verifies for another repository's identity"
  fi
  ok "$name: signature and SBOM verify for this repository's workflows, not for another's"
done

# An image nobody signed is refused: the first image with one label more, pushed
# under its own tag (a new digest).
first=$(basename "${1%%:*}")
unsigned="$REGISTRY/$first:$TAG-unsigned"
printf 'FROM %s\nLABEL org.opencontainers.image.description="unsigned copy, for the check"\n' "$1" | docker build -q -t "$unsigned" - >/dev/null
docker push -q "$unsigned" >/dev/null || fail "could not push $unsigned"
udigest=$(docker inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$unsigned" | grep -F "$REGISTRY/$first@" | head -1)
if cosign verify --certificate-identity-regexp "$IDENTITY" --certificate-oidc-issuer "$ISSUER" "$udigest" >/dev/null 2>&1; then
  fail "an image nobody signed ($udigest) verifies"
fi
ok "an image nobody signed is refused"

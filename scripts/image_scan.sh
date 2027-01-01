#!/usr/bin/env bash
# Scans the API image for known vulnerabilities and writes its SBOM. Fails when
# the image has a HIGH or CRITICAL vulnerability that a fixed package version
# exists for; ones with no fix yet are listed, not failed, because nothing can be
# done about them today. Reviewed exceptions go in .trivyignore, each with a
# reason and a date to look again.
#
#   scripts/image_scan.sh ibn-sina-api:ci        (SBOM in .tmp/images)
#
# The same scan as the haytham-platform and majid-platform builds run, so the
# three images are held to one standard.
#
# Needs docker (runs Trivy in a container).
set -euo pipefail
cd "$(dirname "$0")/.."

TRIVY_IMAGE=${TRIVY_IMAGE:-aquasec/trivy:0.67.2}
OUT=${OUT:-.tmp/images}
CACHE=${TRIVY_CACHE:-$PWD/.tmp/trivy-cache}
mkdir -p "$OUT" "$CACHE"
[[ $# -gt 0 ]] || { echo "usage: $0 IMAGE..." >&2; exit 2; }

trivy() {
  docker run --rm --network host -e HTTPS_PROXY -e https_proxy -e SSL_CERT_FILE \
    -v /var/run/docker.sock:/var/run/docker.sock -v "$CACHE:/root/.cache" -v "$PWD:/work" -w /work \
    ${SSL_CERT_FILE:+-v "$SSL_CERT_FILE:$SSL_CERT_FILE:ro"} \
    "$TRIVY_IMAGE" "$@"
}

# The vulnerability database, once (the SBOM step doesn't need it, the scans do).
trivy image --quiet --download-db-only

failed=0
for image in "$@"; do
  name=$(basename "${image%%:*}")
  # The SBOM (CycloneDX), which CI also attests to the image it signs.
  trivy image --quiet --format cyclonedx --output "$OUT/$name.cdx.json" "$image"
  # Everything HIGH or CRITICAL, for the log.
  trivy image --quiet --skip-db-update --severity HIGH,CRITICAL --format table "$image" || true
  # The gate: HIGH or CRITICAL with a fix available, not in .trivyignore.
  if trivy image --quiet --skip-db-update --severity HIGH,CRITICAL --ignore-unfixed --ignorefile .trivyignore \
    --exit-code 1 --format table "$image" >"$OUT/$name.gate.txt" 2>&1; then
    echo "image scan: ok: $image has no HIGH or CRITICAL vulnerability with a fix available (SBOM $OUT/$name.cdx.json)"
  else
    cat "$OUT/$name.gate.txt"
    echo "image scan: FAIL: $image has HIGH or CRITICAL vulnerabilities with a fix available (above)" >&2
    failed=1
  fi
done
exit "$failed"

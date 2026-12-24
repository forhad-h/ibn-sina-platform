#!/usr/bin/env bash
# kubeconform with its schemas cached and fetched again on a network failure: it downloads one JSON schema per
# kind from raw.githubusercontent.com, and a single failed download fails the whole check. Schemas that arrived
# stay in the cache, so each retry only fetches what is missing. A manifest that is invalid fails at once.
set -uo pipefail
CACHE="${KUBECONFORM_CACHE:-/tmp/kubeconform-cache}"
mkdir -p "$CACHE"
for attempt in 1 2 3 4; do
  out="$(kubeconform -strict -summary -cache "$CACHE" -kubernetes-version "${KUBERNETES_VERSION:-1.31.0}" "$@" 2>&1)"
  status=$?
  echo "$out"
  [ $status -eq 0 ] && exit 0
  # retry only when every problem was a schema download, never for an invalid manifest
  if echo "$out" | grep -q "failed validation: failed downloading schema" \
     && ! echo "$out" | grep -v "failed downloading schema" | grep -q "failed validation\|is invalid"; then
    echo "kubeconform: schema download failed (attempt $attempt), retrying" >&2
    sleep $((attempt * 5))
    continue
  fi
  exit $status
done
exit 1

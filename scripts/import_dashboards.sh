#!/usr/bin/env bash
# Imports Ibn Sina's saved OpenObserve dashboards (infra/observability/dashboards) into the shared telemetry stack
# with bayt-al-hikma's importer (infra/observability/dashboards.mjs, 0.12.0). Needs Node 22 and the stack running
# (docs/observability.md). A dashboard with the same title is replaced, so running it twice leaves one copy.
#   scripts/import_dashboards.sh            import
#   scripts/import_dashboards.sh --verify   import, run every panel's query, and fail if one errors or, for the
#                                           panels that traffic always fills, comes back empty
# Settings: OPENOBSERVE_URL (http://localhost:5080), OPENOBSERVE_USER, OPENOBSERVE_PASSWORD.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/vendor/bayt-al-hikma/infra/observability/dashboards.mjs" ] || "$ROOT/scripts/fetch_bayt.sh"
if [ "${1:-}" != "--verify" ]; then
  exec node "$ROOT/vendor/bayt-al-hikma/infra/observability/dashboards.mjs" "$ROOT/infra/observability/dashboards"
fi
OUT="$(mktemp)"
trap 'rm -f "$OUT"' EXIT
node "$ROOT/vendor/bayt-al-hikma/infra/observability/dashboards.mjs" "$ROOT/infra/observability/dashboards" --verify \
  | tee "$OUT"
# Errors, refusals, answers without sources and warnings may rightly be empty; everything else must have data.
if grep -E 'dashboards: (skipped|ok .*\(0 rows\))' "$OUT" | grep -vE 'errors and refusals|without sources|warnings and errors'; then
  echo "dashboards: the panels above have no data" >&2
  exit 1
fi
echo "dashboards: every panel query ran"

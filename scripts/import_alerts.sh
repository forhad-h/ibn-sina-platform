#!/usr/bin/env bash
# Imports Ibn Sina's OpenObserve alert rules (infra/observability/alerts) into the shared telemetry stack with
# bayt-al-hikma's importer (infra/observability/alerts.mjs, 0.15.0), all notifying one webhook. An alert with the
# same name is replaced, so running it twice leaves one copy. Needs Node 22 and the stack running.
#   scripts/import_alerts.sh            import
#   scripts/import_alerts.sh --verify   import and run every alert's query
#   scripts/import_alerts.sh --fire     also send each alert once and wait for it at a receiver this starts on :9099
# Settings: OPENOBSERVE_URL (http://localhost:5080), OPENOBSERVE_USER, OPENOBSERVE_PASSWORD;
# OBS_ALERT_DESTINATION (ibn-sina-alerts); OBS_ALERT_WEBHOOK_URL (where notifications go: your paging or chat
# webhook in production; default the development receiver, `scripts/import_alerts.sh listen` prints them).
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
[ -f "$ROOT/vendor/bayt-al-hikma/infra/observability/alerts.mjs" ] || "$ROOT/scripts/fetch_bayt.sh"
export OBS_ALERT_DESTINATION="${OBS_ALERT_DESTINATION:-ibn-sina-alerts}"
if [ "${1:-}" = listen ]; then
  exec node "$ROOT/vendor/bayt-al-hikma/infra/observability/alerts.mjs" listen
fi
exec node "$ROOT/vendor/bayt-al-hikma/infra/observability/alerts.mjs" "$ROOT/infra/observability/alerts" "$@"

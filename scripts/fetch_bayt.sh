#!/usr/bin/env sh
# Fetches bayt-al-hikma's release tarball at a pinned version into vendor/bayt-al-hikma, the way its reuse guide
# has Python platforms take it (Ibn Sina doesn't import the TypeScript package; it uses its files):
#   vendor/bayt-al-hikma/infra/observability/   the shared OpenTelemetry Collector + OpenObserve stack
#   vendor/bayt-al-hikma/spec/                  shared contracts
# With --node it also installs the package with npm under vendor/bayt-node, for scripts/verify_audit_with_bayt.mjs
# and scripts/bayt_auth_vectors.mjs.
set -eu
VERSION="${BAYT_AL_HIKMA_VERSION:-0.15.0}"
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
URL="https://github.com/forhad-h/bayt-al-hikma/releases/download/v${VERSION}/bayt-al-hikma-${VERSION}.tgz"
mkdir -p "$ROOT/vendor"
TGZ="$ROOT/vendor/bayt-al-hikma-${VERSION}.tgz"
[ -f "$TGZ" ] || curl -fsSL -o "$TGZ" "$URL"
rm -rf "$ROOT/vendor/bayt-al-hikma" && mkdir -p "$ROOT/vendor/bayt-al-hikma"
tar -xzf "$TGZ" -C "$ROOT/vendor/bayt-al-hikma" --strip-components 1
if [ "${1:-}" = "--node" ]; then
  mkdir -p "$ROOT/vendor/bayt-node"
  cd "$ROOT/vendor/bayt-node"
  [ -f package.json ] || printf '{"name":"bayt-node","private":true,"type":"module"}\n' > package.json
  npm install --silent --no-audit --no-fund "$TGZ" "jose@^6.1.0"   # jose: the /auth module's peer dependency
fi
echo "bayt-al-hikma ${VERSION} in vendor/bayt-al-hikma"

#!/usr/bin/env bash
# Off-cluster copy drill (CI runs it on kind after scripts/k8s_restore_drill.sh): pull the newest backup off the
# cluster with scripts/backup-pull.sh, encrypted with a throwaway passphrase, decrypt it here, restore it into a
# Postgres outside the cluster (a pgvector container on this machine) and check it has the same rows as live.
set -euo pipefail
NS="${IBN_SINA_NAMESPACE:-ibn-sina}"
REL="${IBN_SINA_RELEASE:-ibn-sina}"
work="$(mktemp -d)"; ctr="ibn-sina-offsite-$$"
cleanup() { docker rm -f "$ctr" >/dev/null 2>&1 || true; rm -rf "$work"; }
trap cleanup EXIT
psql_live() { kubectl -n "$NS" exec "statefulset/$REL-db" -- sh -c "psql -U \"\$POSTGRES_USER\" -d ibnsina -tAc \"$1\""; }

head -c 32 /dev/urandom | base64 > "$work/pass"
"$(dirname "$0")/backup-pull.sh" --namespace "$NS" --release "$REL" --to "$work/offsite" --encrypt-passfile "$work/pass"
enc="$(ls -1 "$work"/offsite/*.dump.enc | head -n 1)"
name="$(basename "$enc" .enc)"
if head -c 5 "$enc" | grep -q PGDMP; then echo "the copy is not encrypted"; exit 1; fi
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass "file:$work/pass" -in "$enc" -out "$work/$name"
want="$(cut -d' ' -f1 "$work/offsite/$name.sha256")"; got="$(sha256sum "$work/$name" | cut -d' ' -f1)"
[ "$want" = "$got" ] || { echo "decrypted dump does not match the checksum taken in the cluster"; exit 1; }
echo "ok: $name copied off the cluster encrypted, decrypted and matches the in-cluster checksum"

# A second pull (as nightly cron would run it) copies nothing new and keeps the copy it has.
"$(dirname "$0")/backup-pull.sh" --namespace "$NS" --release "$REL" --to "$work/offsite" \
  --encrypt-passfile "$work/pass" --keep-days 7 --keep 5 | tee "$work/again.log"
grep -q "already here" "$work/again.log" || { echo "the second pull copied the same dump again"; exit 1; }
[ -f "$enc" ] || { echo "the second pull removed the copy"; exit 1; }
echo "ok: a second pull skips the dump already copied and keeps it"

docker run -d --name "$ctr" -e POSTGRES_PASSWORD=offsite -e POSTGRES_DB=restore pgvector/pgvector:pg16 >/dev/null
for _ in $(seq 1 60); do docker exec "$ctr" pg_isready -U postgres -d restore >/dev/null 2>&1 && break; sleep 1; done
docker cp "$work/$name" "$ctr:/tmp/$name"
docker exec "$ctr" pg_restore --no-owner --no-privileges --exit-on-error -U postgres -d restore "/tmp/$name"
for table in documents document_chunks briefings briefing_artifacts audit_log; do
  a="$(psql_live "SELECT count(*) FROM $table")"
  b="$(docker exec "$ctr" psql -U postgres -d restore -tAc "SELECT count(*) FROM $table")"
  [ "$a" = "$b" ] || { echo "$table: $a rows live, $b in the off-cluster restore"; exit 1; }
  echo "ok: $table has $b rows in the off-cluster restore, as live"
done
echo "off-cluster drill: all checks passed"

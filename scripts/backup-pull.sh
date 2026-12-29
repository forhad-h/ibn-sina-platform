#!/usr/bin/env bash
# Copies database backups from the cluster's backup volume to this machine, so a copy lives outside the cluster
# without any storage account: run it from a machine (or a host's cron) with kubectl access, then keep the files
# wherever you keep other offline copies. Each dump is checked against a SHA-256 taken inside the cluster, and can
# be encrypted with a passphrase file before it is written here (openssl, AES-256, PBKDF2).
#
#   scripts/backup-pull.sh --to /srv/ibn-sina-backups                        # the newest dump
#   scripts/backup-pull.sh --to /srv/ibn-sina-backups --all                  # every dump on the volume
#   scripts/backup-pull.sh --to ./offsite --encrypt-passfile ~/.ibn-sina-backup-pass
#   scripts/backup-pull.sh --to /srv/ibn-sina-backups --keep-days 30 --keep 10   # then drop old copies here
#   scripts/backup-pull.sh --to /srv/ibn-sina-backups --keep-days 30 --prune-only  # only drop old copies
#   options: --namespace (ibn-sina) --release (ibn-sina) --claim (<release>-backups)
#
# A dump already here with the same checksum is not copied again. Old copies are dropped only after a successful
# pull (or with --prune-only), only files this script writes (ibn-sina-<UTC time>.dump, .dump.enc and .sha256),
# and never the newest copy: --keep-days N drops copies taken more than N days ago (by the time in the file name,
# not the file's date), --keep N keeps only the newest N; with both, a copy goes when either says so.
#
# Decrypt:  openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 -pass file:PASSFILE -in X.dump.enc -out X.dump
# Restore:  docs/backup.md
set -euo pipefail
NS=ibn-sina; REL=ibn-sina; CLAIM=""; DEST=""; ALL=0; PASSFILE=""; KEEP_DAYS=""; KEEP=""; PRUNE_ONLY=0
while [ $# -gt 0 ]; do
  case "$1" in
    --namespace) NS="$2"; shift 2 ;;
    --release) REL="$2"; shift 2 ;;
    --claim) CLAIM="$2"; shift 2 ;;
    --to) DEST="$2"; shift 2 ;;
    --all) ALL=1; shift ;;
    --encrypt-passfile) PASSFILE="$2"; shift 2 ;;
    --keep-days) KEEP_DAYS="$2"; shift 2 ;;
    --keep) KEEP="$2"; shift 2 ;;
    --prune-only) PRUNE_ONLY=1; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
done
[ -n "$DEST" ] || { echo "usage: $0 --to DIR [--all] [--encrypt-passfile FILE] [--keep-days N] [--keep N] [--prune-only] [--namespace NS] [--release NAME]" >&2; exit 2; }
[ -z "$PASSFILE" ] || [ -s "$PASSFILE" ] || { echo "passphrase file $PASSFILE is missing or empty" >&2; exit 2; }
for n in "$KEEP_DAYS" "$KEEP"; do
  [ -z "$n" ] || [[ "$n" =~ ^[1-9][0-9]*$ ]] || { echo "--keep-days and --keep take a whole number of 1 or more" >&2; exit 2; }
done
[ "$PRUNE_ONLY" = 0 ] || [ -n "$KEEP_DAYS$KEEP" ] || { echo "--prune-only needs --keep-days or --keep" >&2; exit 2; }
CLAIM="${CLAIM:-$REL-backups}"
mkdir -p "$DEST"

# Old copies here: by the UTC time in the name (ibn-sina-20261224T021500Z), newest kept whatever the rules say.
prune() {
  [ -n "$KEEP_DAYS$KEEP" ] || return 0
  local cutoff="" stamps stamp i=0 why
  if [ -n "$KEEP_DAYS" ]; then
    cutoff="$(date -u -d "-$KEEP_DAYS days" +%Y%m%dT%H%M%SZ 2>/dev/null || date -u -v"-${KEEP_DAYS}d" +%Y%m%dT%H%M%SZ)"
  fi
  stamps="$(find "$DEST" -maxdepth 1 -type f \( -name 'ibn-sina-*.dump' -o -name 'ibn-sina-*.dump.enc' \) \
    | sed -nE 's#.*/ibn-sina-([0-9]{8}T[0-9]{6}Z)\.dump(\.enc)?$#\1#p' | sort -ru)"
  for stamp in $stamps; do
    i=$((i + 1)); why=""
    [ "$i" = 1 ] && continue   # the newest copy always stays
    if [ -n "$KEEP" ] && [ "$i" -gt "$KEEP" ]; then why="more than $KEEP copies"; fi
    if [ -n "$cutoff" ] && [[ "$stamp" < "$cutoff" ]]; then why="older than $KEEP_DAYS days"; fi
    [ -n "$why" ] || continue
    rm -f "$DEST/ibn-sina-$stamp.dump" "$DEST/ibn-sina-$stamp.dump.enc" "$DEST/ibn-sina-$stamp.dump.sha256"
    echo "dropped ibn-sina-$stamp from $DEST ($why)"
  done
}
if [ "$PRUNE_ONLY" = 1 ]; then prune; exit 0; fi
POD="$REL-backup-pull-$(date +%s)"
k() { kubectl -n "$NS" "$@"; }
cleanup() { k delete pod "$POD" --ignore-not-found --wait=false >/dev/null 2>&1 || true; }
trap cleanup EXIT

# A short-lived pod that mounts the backup volume read-only (non-root, no privileges, no network use).
k apply -f - >/dev/null <<YAML
apiVersion: v1
kind: Pod
metadata:
  name: $POD
  labels: {app.kubernetes.io/component: backup-pull, app.kubernetes.io/instance: $REL}
spec:
  restartPolicy: Never
  automountServiceAccountToken: false
  securityContext: {runAsNonRoot: true, runAsUser: 999, runAsGroup: 999, fsGroup: 999, seccompProfile: {type: RuntimeDefault}}
  containers:
    - name: pull
      image: pgvector/pgvector:pg16
      command: ["sleep", "900"]
      securityContext: {allowPrivilegeEscalation: false, readOnlyRootFilesystem: true, capabilities: {drop: ["ALL"]}}
      volumeMounts:
        - {name: backups, mountPath: /backups, readOnly: true}
        - {name: tmp, mountPath: /tmp}
  volumes:
    - name: backups
      persistentVolumeClaim: {claimName: $CLAIM, readOnly: true}
    - name: tmp
      emptyDir: {}
YAML
k wait --for=condition=Ready "pod/$POD" --timeout=180s >/dev/null

if [ "$ALL" = 1 ]; then
  mapfile -t files < <(k exec "$POD" -- sh -c 'ls -1t /backups/ibn-sina-*.dump 2>/dev/null')
else
  mapfile -t files < <(k exec "$POD" -- sh -c 'ls -1t /backups/ibn-sina-*.dump 2>/dev/null | head -n 1')
fi
[ "${#files[@]}" -gt 0 ] && [ -n "${files[0]}" ] || { echo "no dumps on volume $CLAIM" >&2; exit 1; }

for remote in "${files[@]}"; do
  name="$(basename "$remote")"
  want="$(k exec "$POD" -- sha256sum "$remote" | cut -d' ' -f1)"
  if [ -f "$DEST/$name.sha256" ] && [ "$(cut -d' ' -f1 "$DEST/$name.sha256")" = "$want" ] \
     && { [ -f "$DEST/$name" ] || [ -f "$DEST/$name.enc" ]; }; then
    echo "$name is already here (same checksum)"; continue
  fi
  tmp="$DEST/.$name.part"
  k exec "$POD" -- cat "$remote" > "$tmp"
  got="$(sha256sum "$tmp" | cut -d' ' -f1)"
  if [ "$got" != "$want" ]; then rm -f "$tmp"; echo "$name: checksum mismatch after copying" >&2; exit 1; fi
  if [ -n "$PASSFILE" ]; then
    openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt -pass "file:$PASSFILE" -in "$tmp" -out "$DEST/$name.enc"
    rm -f "$tmp"
    echo "$want  $name" > "$DEST/$name.sha256"   # the checksum of the dump inside, for after decryption
    echo "copied $name -> $DEST/$name.enc (encrypted, sha256 $want)"
  else
    mv "$tmp" "$DEST/$name"
    echo "$want  $name" > "$DEST/$name.sha256"
    echo "copied $name -> $DEST/$name (sha256 $want)"
  fi
done
prune

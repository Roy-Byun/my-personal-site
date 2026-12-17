#!/bin/sh
# Nightly Postgres backup for the personal site (runs in the db-backup container).
#
# Every 10 minutes: if the newest backup is older than 24 h (or there is none),
# take a new one. Checking age instead of a fixed clock time means a backup is
# never skipped because the Mini PC was off or restarting at the scheduled hour.
#
# Files: $BACKUP_DIR/site-YYYY-MM-DD_HHMM.dump (pg_dump custom format, compressed)
# Restore: see README "Database backups".
set -eu

BACKUP_DIR="${BACKUP_DIR:-/backups}"
KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
INTERVAL_SECONDS="${BACKUP_INTERVAL_SECONDS:-86400}"
mkdir -p "$BACKUP_DIR"

log() { echo "[db-backup] $(date -u +%Y-%m-%dT%H:%M:%SZ) $*"; }

backup() {
  stamp=$(date +%Y-%m-%d_%H%M)
  tmp="$BACKUP_DIR/.site-$stamp.dump.partial"
  out="$BACKUP_DIR/site-$stamp.dump"
  if pg_dump --format=custom --no-owner --file="$tmp" \
       && pg_restore --list "$tmp" >/dev/null; then
    # Only a dump that pg_restore can read gets a real name.
    mv "$tmp" "$out"
    log "ok $(basename "$out") ($(du -h "$out" | cut -f1))"
    find "$BACKUP_DIR" -maxdepth 1 -name 'site-*.dump' -mtime +"$KEEP_DAYS" -print -delete \
      | while read -r f; do log "pruned $(basename "$f")"; done
  else
    rm -f "$tmp"
    log "FAILED, will retry in 10 minutes"
    return 1
  fi
}

newest_age() {
  newest=$(ls -1t "$BACKUP_DIR"/site-*.dump 2>/dev/null | head -n 1 || true)
  if [ -z "$newest" ]; then echo 999999999; return; fi
  echo $(( $(date +%s) - $(stat -c %Y "$newest") ))
}

if [ "${1:-}" = "--once" ]; then backup; exit $?; fi

log "started: dir=$BACKUP_DIR keep=${KEEP_DAYS}d"
while true; do
  if [ "$(newest_age)" -ge "$INTERVAL_SECONDS" ]; then backup || true; fi
  sleep 600
done

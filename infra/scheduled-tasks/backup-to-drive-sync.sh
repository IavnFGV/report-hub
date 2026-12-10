#!/usr/bin/env bash
# Copy Report Hub data into the Google Drive sync folder (pushed by infra-vps):
# - SQLite snapshots (<data>/backups, written only when data changed), newest KEEP;
# - stored report archives (<data>/reports/<id>/attachment.zip), add-only:
#   they are the originals for re-parsing after a format/fingerprint change.
set -euo pipefail

SERVICE_NAME="${SERVICE_NAME:-report-hub}"
DATA_DIR="${DATA_DIR:-/srv/services/${SERVICE_NAME}}"
SYNC_DIR="${SYNC_DIR:-/srv/drive-sync/services/${SERVICE_NAME}}"
KEEP_COUNT="${KEEP_COUNT:-14}"

log() { printf '[%s] %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$*"; }

mkdir -p "${SYNC_DIR}/backups" "${SYNC_DIR}/reports"

copied=0
while IFS= read -r -d '' file; do
  target="${SYNC_DIR}/backups/$(basename "$file")"
  if [ ! -e "$target" ]; then cp -p "$file" "$target"; copied=$((copied + 1)); fi
done < <(find "${DATA_DIR}/backups" -maxdepth 1 -type f -name 'report-hub-*.sqlite3.gz' -print0 2>/dev/null)

mapfile -t old < <(find "${SYNC_DIR}/backups" -maxdepth 1 -type f -name 'report-hub-*.sqlite3.gz' | sort -r | tail -n +"$((KEEP_COUNT + 1))")
for file in "${old[@]}"; do rm -f "$file"; done

reports=0
while IFS= read -r -d '' file; do
  id="$(basename "$(dirname "$file")")"
  target="${SYNC_DIR}/reports/${id}.zip"
  if [ ! -e "$target" ]; then cp -p "$file" "$target"; reports=$((reports + 1)); fi
done < <(find "${DATA_DIR}/reports" -mindepth 2 -maxdepth 2 -type f -name 'attachment.zip' -print0 2>/dev/null)

log "db snapshots copied=${copied} pruned=${#old[@]}; report archives copied=${reports}"

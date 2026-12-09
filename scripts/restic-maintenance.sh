#!/usr/bin/env bash
# Weekly restic integrity check plus index/pack compaction that keeps every
# snapshot (RETENTION_POLICY=keep-all: this script never runs "forget").
#
# 1. restic check, reading a rotating 1/8 of the pack data (full read every 8 weeks).
# 2. Only if the check passed and the index has fragmented again: "prune --dry-run"
#    must produce its usual plan. With every snapshot kept, prune only drops data that no
#    snapshot references ("this removes": unused blobs in repacked packs; "to
#    delete": whole unused packs, e.g. left by an interrupted backup); both
#    amounts are logged. Then "prune" repacks the small per-run packs and rewrites
#    the index. The snapshot files must be unchanged afterwards and a metadata
#    check must pass.
# Runs under the shared backup lock (directory + .backup.lock), like backup_lock.py.
# Any failure exits nonzero and records ok=false in config/restic-maintenance.json,
# which backup_health.py reports.
set -uo pipefail
umask 077

BASE=${GITHUB_BACKUP_BASE:-/opt/github-backup-forgejo}
RESTIC=${RESTIC_BIN:-/usr/bin/restic}
LOCK_WAIT=${LOCK_WAIT:-1800}
COMPACT_MIN_INDEX_FILES=${COMPACT_MIN_INDEX_FILES:-500}
STATUS=$BASE/config/restic-maintenance.json
# restic check keeps a temporary cache in TMPDIR; /tmp is RAM-backed tmpfs here.
export TMPDIR=${TMPDIR:-/var/tmp}

log() { printf '%s %s\n' "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$*"; }
repo() { "$RESTIC" --repo "$BASE/snapshots" --insecure-no-password "$@"; }
count() { find "$BASE/snapshots/$1" -type f | wc -l; }

status() {  # status OK STEP: atomically record a nonsecret result
    local temporary
    temporary=$(mktemp "$BASE/config/.restic-maintenance-XXXXXX") || return 1
    printf '{"schema": 1, "finished_epoch": %s, "ok": %s, "step": "%s", "index_files": %s, "snapshot_files": %s}\n' \
        "$(date +%s)" "$1" "$2" "$(count index)" "$(count snapshots)" >"$temporary" &&
        mv -f "$temporary" "$STATUS" || { rm -f "$temporary"; return 1; }
}

fail() {
    log "ERROR restic maintenance failed at step $1"
    status false "$1"
    exit 1
}

cd "$BASE" || exit 1
exec 8<"$BASE" && flock -w "$LOCK_WAIT" 8 &&
    exec 9>>"$BASE/.backup.lock" && flock -w "$LOCK_WAIT" 9 ||
    { log "ERROR could not acquire the backup lock within ${LOCK_WAIT}s"; fail lock; }

snapshots_before=$(cd snapshots/snapshots && ls -1 | sort | sha256sum)
part=$(( $(date +%s) / 604800 % 8 + 1 ))
log "restic check, reading data subset $part/8"
repo check --read-data-subset="$part/8" || fail check

index_files=$(count index)
if (( index_files < COMPACT_MIN_INDEX_FILES )); then
    log "Index has $index_files files (< $COMPACT_MIN_INDEX_FILES); no compaction needed"
    status true check
    exit 0
fi

log "Index has $index_files files; checking the prune plan"
plan=$(repo prune --dry-run 2>&1) || { printf '%s\n' "$plan"; fail prune-plan; }
printf '%s\n' "$plan"
# Both lines must be present (output format check); both count only data that
# no snapshot references, and are logged.
removes=$(sed -nE 's|^this removes: +([0-9]+ blobs / .+)$|\1|p' <<<"$plan")
delete=$(sed -nE 's|^to delete: +([0-9]+ blobs / .+)$|\1|p' <<<"$plan")
[[ -n $removes && -n $delete ]] || fail prune-guard
log "Prune drops unreferenced data: repack removes $removes; deletes $delete"

log "Compacting index and small packs (no snapshot is removed)"
repo prune || fail prune
snapshots_after=$(cd snapshots/snapshots && ls -1 | sort | sha256sum)
[[ $snapshots_before == "$snapshots_after" ]] || fail snapshot-files-changed
log "Index now has $(count index) files; verifying repository metadata"
repo check || fail post-prune-check
status true compacted

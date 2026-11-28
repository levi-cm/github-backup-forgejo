#!/usr/bin/env bash
set -euo pipefail
umask 077

BASE=${GITHUB_BACKUP_BASE:-/opt/github-backup-forgejo}
RESTIC_BIN=${RESTIC_BIN:-/usr/bin/restic}
GIT_BIN=${GIT_BIN:-/usr/bin/git}
SNAPSHOTS="$BASE/snapshots"
RESTORE_ROOT="$BASE/restore"

usage() {
  echo "Usage: $0 SNAPSHOT_ID OWNER REPOSITORY [DESTINATION_NAME]" >&2
  exit 2
}

[[ $# -ge 3 && $# -le 4 ]] || usage
SNAPSHOT_ID=$1
OWNER=$2
REPOSITORY=$3
DESTINATION_NAME=${4:-"$(date -u +%Y%m%dT%H%M%SZ)-$OWNER-$REPOSITORY"}

for value in "$OWNER" "$REPOSITORY" "$DESTINATION_NAME"; do
  [[ "$value" =~ ^[A-Za-z0-9._-]+$ ]] || { echo "Invalid owner, repository, or destination name" >&2; exit 2; }
done

TARGET="$RESTORE_ROOT/$DESTINATION_NAME"
[[ ! -e "$TARGET" ]] || { echo "Refusing to overwrite existing restore destination: $TARGET" >&2; exit 3; }
mkdir -p "$RESTORE_ROOT"

"$RESTIC_BIN" --repo "$SNAPSHOTS" --insecure-no-password restore "$SNAPSHOT_ID" \
  --target "$TARGET" --include "/data/$OWNER/repositories/$REPOSITORY"

REPO_ROOT="$TARGET/data/$OWNER/repositories/$REPOSITORY"
MIRROR="$REPO_ROOT/repository"
[[ -d "$MIRROR" ]] || { echo "Restored repository mirror not found at $MIRROR" >&2; exit 4; }

IS_BARE=$("$GIT_BIN" --git-dir="$MIRROR" rev-parse --is-bare-repository)
[[ "$IS_BARE" == true ]] || { echo "Restored repository is not bare: $MIRROR" >&2; exit 4; }
"$GIT_BIN" --git-dir="$MIRROR" fsck --full
BRANCHES=$($GIT_BIN --git-dir="$MIRROR" for-each-ref --format='%(refname)' refs/heads refs/remotes | wc -l)
TAGS=$($GIT_BIN --git-dir="$MIRROR" for-each-ref --format='%(refname)' refs/tags | wc -l)
COMMITS=$($GIT_BIN --git-dir="$MIRROR" rev-list --all --count)
printf 'Verified restored mirror: %s commits, %s branches/remote refs, %s tags\n' "$COMMITS" "$BRANCHES" "$TAGS"

if [[ -d "$MIRROR/lfs/objects" ]] && find "$MIRROR/lfs/objects" -type f -print -quit | grep -q .; then
  "$GIT_BIN" --git-dir="$MIRROR" lfs fsck --objects
  echo 'Verified restored Git LFS objects.'
else
  echo 'Selected repository has no stored Git LFS objects.'
fi

printf 'Restore location: %s\n' "$TARGET"

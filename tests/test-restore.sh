#!/usr/bin/env bash
set -euo pipefail

SCRIPT=${1:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/scripts/restore.sh}
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT"/{bin,base/{restore,snapshots}}
: >"$TEST_ROOT/calls"

cat >"$TEST_ROOT/bin/restic" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'restic' >>"$CALLS"
printf ' %q' "$@" >>"$CALLS"
printf '\n' >>"$CALLS"
target=''
while (($#)); do
  if [[ "$1" == --target ]]; then target=$2; shift 2; else shift; fi
done
mkdir -p "$target/data/example/repositories/demo/repository/refs/heads"
printf 'ref: refs/heads/main\n' >"$target/data/example/repositories/demo/repository/HEAD"
EOF
cat >"$TEST_ROOT/bin/git" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'git' >>"$CALLS"
printf ' %q' "$@" >>"$CALLS"
printf '\n' >>"$CALLS"
exit 0
EOF
chmod +x "$TEST_ROOT/bin/restic" "$TEST_ROOT/bin/git"

CALLS="$TEST_ROOT/calls" GITHUB_BACKUP_BASE="$TEST_ROOT/base" \
  RESTIC_BIN="$TEST_ROOT/bin/restic" GIT_BIN="$TEST_ROOT/bin/git" \
  "$SCRIPT" abc123 example demo restored >/dev/null

grep -q -- '--insecure-no-password' "$TEST_ROOT/calls"
grep -q -- '--include /data/example/repositories/demo' "$TEST_ROOT/calls"
grep -q 'git --git-dir=' "$TEST_ROOT/calls"

if CALLS="$TEST_ROOT/calls" GITHUB_BACKUP_BASE="$TEST_ROOT/base" \
    RESTIC_BIN="$TEST_ROOT/bin/restic" GIT_BIN="$TEST_ROOT/bin/git" \
    "$SCRIPT" abc123 example demo restored >/dev/null 2>&1; then
  echo 'restore overwrote an existing destination' >&2
  exit 1
fi

echo 'restore tests passed'

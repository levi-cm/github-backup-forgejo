#!/usr/bin/env bash
set -euo pipefail

SCRIPT=${1:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/scripts/restore.sh}
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT
mkdir -p "$TEST_ROOT"/{bin,base/{restore,snapshots}}
: >"$TEST_ROOT/calls"

export GIT_CONFIG_NOSYSTEM=1 GIT_CONFIG_GLOBAL=/dev/null GIT_ALLOW_PROTOCOL=file
git init -q --template= -b main "$TEST_ROOT/source"
git -C "$TEST_ROOT/source" -c user.name='Restore Fixture' \
  -c user.email=fixture@example.invalid commit -q --allow-empty -m 'Restore fixture'
git -C "$TEST_ROOT/source" tag fixture-v1
git clone -q --mirror "$TEST_ROOT/source" "$TEST_ROOT/bare"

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
mirror="$target/data/example/repositories/demo/repository"
mkdir -p "$mirror"
cp -R "$SNAPSHOT_MIRROR"/. "$mirror"
EOF
cat >"$TEST_ROOT/bin/git" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'git' >>"$CALLS"
printf ' %q' "$@" >>"$CALLS"
printf '\n' >>"$CALLS"
exec /usr/bin/git "$@"
EOF
chmod +x "$TEST_ROOT/bin/restic" "$TEST_ROOT/bin/git"

CALLS="$TEST_ROOT/calls" GITHUB_BACKUP_BASE="$TEST_ROOT/base" \
  SNAPSHOT_MIRROR="$TEST_ROOT/bare" \
  RESTIC_BIN="$TEST_ROOT/bin/restic" GIT_BIN="$TEST_ROOT/bin/git" \
  "$SCRIPT" abc123 example demo restored >"$TEST_ROOT/bare.log"

grep -q '^Verified restored mirror: 1 commits, 1 branches/remote refs, 1 tags$' "$TEST_ROOT/bare.log"
grep -q -- '--insecure-no-password' "$TEST_ROOT/calls"
grep -q -- '--include /data/example/repositories/demo' "$TEST_ROOT/calls"
grep -q 'git --git-dir=' "$TEST_ROOT/calls"

if CALLS="$TEST_ROOT/calls" GITHUB_BACKUP_BASE="$TEST_ROOT/base" \
    SNAPSHOT_MIRROR="$TEST_ROOT/bare" \
    RESTIC_BIN="$TEST_ROOT/bin/restic" GIT_BIN="$TEST_ROOT/bin/git" \
    "$SCRIPT" abc123 example demo restored >/dev/null 2>&1; then
  echo 'restore overwrote an existing destination' >&2
  exit 1
fi

if CALLS="$TEST_ROOT/calls" GITHUB_BACKUP_BASE="$TEST_ROOT/base" \
    SNAPSHOT_MIRROR="$TEST_ROOT/source/.git" \
    RESTIC_BIN="$TEST_ROOT/bin/restic" GIT_BIN="$TEST_ROOT/bin/git" \
    "$SCRIPT" abc123 example demo nonbare >"$TEST_ROOT/nonbare.log" 2>&1; then
  echo 'restore accepted non-bare Git metadata (exit 0)' >&2
  exit 1
fi

nonbare="$TEST_ROOT/base/restore/nonbare/data/example/repositories/demo/repository"
[[ "$(git --git-dir="$nonbare" rev-parse --is-bare-repository)" == false ]]
if grep -q '^Verified restored mirror:' "$TEST_ROOT/nonbare.log"; then
  echo 'restore verified non-bare Git metadata' >&2
  exit 1
fi

echo 'restore tests passed'

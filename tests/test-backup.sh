#!/usr/bin/env bash
set -euo pipefail

SCRIPT=${1:-$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)/scripts/backup.sh}
export GIT_LFS_BIN=${GIT_LFS_BIN:-/usr/bin/true}
TEST_ROOT=$(mktemp -d)
trap 'rm -rf "$TEST_ROOT"' EXIT

make_fixture() {
  local fixture=$1
  mkdir -p "$fixture"/{bin,base/{data,test-owner/repositories,config,scripts,logs,restore,snapshots}}
  mkdir -p "$fixture/base/data/test-owner/repositories/preserved-repo"
  printf 'sample-org\n' >"$fixture/base/config/owners.conf"
  cat >"$fixture/base/config/settings.conf" <<'EOF'
LOW_FREE_PERCENT=15
FULL_REFRESH_DAYS=7
RETENTION_POLICY=keep-all
ALLOW_LOW_SPACE=0
EOF
  printf 'readme\n' >"$fixture/base/README.md"

  cat >"$fixture/bin/gh" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in
  auth) exit 0 ;;
  api)
    if [[ "$*" == *'affiliation=collaborator'* ]]; then
      :  # no collaborator/organization-member repositories
    elif [[ "$*" == *'/user/repos?'* ]]; then
      printf 'live-repo\t1\t2026-09-01T00:00:00Z\t2026-09-01T00:00:00Z\n'
    elif [[ "$*" == *'/orgs/sample-org/repos?'* ]]; then
      printf 'org-repo\t1\t2026-09-01T00:00:00Z\t2026-09-01T00:00:00Z\n'
    elif [[ "$*" == *rate_limit* ]]; then
      printf '5000\t1790000000\n'
    else
      printf 'test-owner\n'
    fi
    ;;
  *) exit 2 ;;
esac
EOF

  cat >"$fixture/bin/restic" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'restic' >>"$CALLS"
printf ' %q' "$@" >>"$CALLS"
printf '\n' >>"$CALLS"
if [[ " $* " == *' --tag pre-update '* ]] && [[ "${FAIL_PRE:-0}" == 1 ]]; then
  exit 1
fi
if [[ " $* " == *' --tag post-'* ]] && grep -ERq 'ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+' "$GITHUB_BACKUP_BASE/data"; then
  echo 'post snapshot attempted while a Git remote still contained a token' >&2
  exit 91
fi
exit 0
EOF

  cat >"$fixture/bin/github-backup" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
printf 'github-backup' >>"$CALLS"
printf ' %q' "$@" >>"$CALLS"
printf '\n' >>"$CALLS"
if [[ "${FAIL_OWNER:-}" == "${1:-}" ]]; then
  exit 1
fi
owner=$1
shift
output=''
while (($#)); do
  if [[ "$1" == --output-directory ]]; then output=$2; shift 2; else shift; fi
done
mkdir -p "$output/repositories/demo/repository"
/usr/bin/git init --bare -q "$output/repositories/demo/repository"
fake_token='ghp_'"FAKEFAKEFAKE"
/usr/bin/git --git-dir="$output/repositories/demo/repository" remote add origin "https://$fake_token:x-oauth-basic@github.com/$owner/demo.git"
exit 0
EOF
  chmod +x "$fixture/bin/gh" "$fixture/bin/restic" "$fixture/bin/github-backup"
}

test_pre_snapshot_failure_blocks_updates() {
  local fixture=$TEST_ROOT/pre-fail
  make_fixture "$fixture"
  : >"$fixture/calls"
  if CALLS="$fixture/calls" FAIL_PRE=1 GITHUB_BACKUP_BASE="$fixture/base" \
      GH_BIN="$fixture/bin/gh" RESTIC_BIN="$fixture/bin/restic" \
      GITHUB_BACKUP_BIN="$fixture/bin/github-backup" "$SCRIPT" --full >/dev/null 2>&1; then
    echo 'expected pre-snapshot failure' >&2
    return 1
  fi
  ! grep -q '^github-backup ' "$fixture/calls"
}

test_success_uses_complete_mirror_flags_and_unencrypted_restic() {
  local fixture=$TEST_ROOT/success
  make_fixture "$fixture"
  : >"$fixture/calls"
  if ! CALLS="$fixture/calls" GITHUB_BACKUP_BASE="$fixture/base" \
      GH_BIN="$fixture/bin/gh" RESTIC_BIN="$fixture/bin/restic" \
      GITHUB_BACKUP_BIN="$fixture/bin/github-backup" "$SCRIPT" --full >/dev/null; then
    tail -50 "$fixture/base"/logs/run-*.log >&2
    cat "$fixture/calls" >&2
    return 1
  fi

  grep -q 'github-backup test-owner ' "$fixture/calls"
  grep -q 'github-backup sample-org ' "$fixture/calls"
  for flag in token-from-gh repositories private fork bare no-prune lfs wikis issues issue-comments issue-events issue-timeline pulls pull-comments pull-reviews pull-commits pull-details labels milestones discussions releases assets attachments; do
    grep -q -- "--$flag" "$fixture/calls" || { echo "missing --$flag" >&2; return 1; }
  done
  awk '/^restic / && $0 !~ /--insecure-no-password/ { bad=1 } END { exit bad }' "$fixture/calls"
  grep -q -- '--tag pre-update' "$fixture/calls"
  grep -q -- '--tag post-success' "$fixture/calls"
  ! grep -ERq 'ghp_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+' "$fixture/base/data"
}

test_owner_failure_continues_and_snapshots_error_state() {
  local fixture=$TEST_ROOT/owner-fail
  make_fixture "$fixture"
  : >"$fixture/calls"
  if CALLS="$fixture/calls" FAIL_OWNER=test-owner GITHUB_BACKUP_BASE="$fixture/base" \
      GH_BIN="$fixture/bin/gh" RESTIC_BIN="$fixture/bin/restic" \
      GITHUB_BACKUP_BIN="$fixture/bin/github-backup" "$SCRIPT" --full >/dev/null 2>&1; then
    echo 'expected owner failure' >&2
    return 1
  fi
  grep -q 'github-backup sample-org ' "$fixture/calls"
  grep -q -- '--tag post-errors' "$fixture/calls"
  grep -q '^STATUS=errors$' "$fixture/base/config/last-result.env"
}

test_pre_snapshot_failure_blocks_updates
test_success_uses_complete_mirror_flags_and_unencrypted_restic
test_owner_failure_continues_and_snapshots_error_state
echo 'backup tests passed'

#!/usr/bin/env bash
set -euo pipefail
umask 077

FORGEJO_BIN=${FORGEJO_BIN:-/usr/local/bin/forgejo}
FORGEJO_RUN_USER=${FORGEJO_RUN_USER:-forgejo}
FORGEJO_WORK_PATH=${FORGEJO_WORK_PATH:-/var/lib/forgejo}
FORGEJO_APP_INI=${FORGEJO_APP_INI:-/etc/forgejo/app.ini}
FORGEJO_URL=${FORGEJO_URL:-https://127.0.0.1:48731}
FORGEJO_CA_FILE=${FORGEJO_CA_FILE:-/etc/github-backup-forgejo/forgejo-ca.crt}
FORGEJO_SYNC_TOKEN_FILE=${FORGEJO_SYNC_TOKEN_FILE:-/etc/github-backup-forgejo/forgejo-sync.token}
FORGEJO_READER_SECRETS_DIR=${FORGEJO_READER_SECRETS_DIR:-/root/.config/forgejo/readers}
FORGEJO_ORGANIZATION=${FORGEJO_ORGANIZATION:-example-owner}
FORGEJO_READER_TEAM=${FORGEJO_READER_TEAM:-Readers}
FORGEJO_ADMIN_USERNAME=${FORGEJO_ADMIN_USERNAME:-backup-admin}
CURL_BIN=${CURL_BIN:-/usr/bin/curl}

usage() {
  cat <<'EOF'
Usage:
  forgejo-user.sh create USERNAME [EMAIL]
  forgejo-user.sh revoke USERNAME

Creates or revokes one private, read-only Forgejo account. Creation writes the
password and read-only repository, organization, and user token to a root-only
credential file; no secret is printed. The account is added to the organization's
all-repository Readers team.
EOF
}

die() {
  printf 'forgejo-user: %s\n' "$*" >&2
  exit 2
}

validate_username() {
  local username=$1
  [[ "$username" =~ ^[a-z0-9]([a-z0-9.-]{0,38}[a-z0-9])?$ ]] ||
    die 'username must be 1-40 lowercase letters, digits, dots, or hyphens'
  case "$username" in
    "$FORGEJO_ADMIN_USERNAME"|forgejo-sync) die 'reserved account name' ;;
  esac
}

run_forgejo() {
  local current_identity
  current_identity=$(id -u)
  if [[ "$FORGEJO_RUN_USER" == "$current_identity" ]] ||
     [[ "$FORGEJO_RUN_USER" == "$(id -un)" ]]; then
    "$FORGEJO_BIN" --work-path "$FORGEJO_WORK_PATH" --config "$FORGEJO_APP_INI" "$@"
  else
    runuser -u "$FORGEJO_RUN_USER" -- \
      "$FORGEJO_BIN" --work-path "$FORGEJO_WORK_PATH" --config "$FORGEJO_APP_INI" "$@"
  fi
}

user_exists() {
  run_forgejo admin user list 2>/dev/null |
    awk -v wanted="$1" 'NR > 1 && $2 == wanted { found=1 } END { exit !found }'
}

make_auth_header() {
  local header_file=$1 token
  [[ -r "$FORGEJO_SYNC_TOKEN_FILE" ]] || die "cannot read $FORGEJO_SYNC_TOKEN_FILE"
  IFS= read -r token <"$FORGEJO_SYNC_TOKEN_FILE"
  [[ -n "$token" ]] || die 'Forgejo synchronization token is empty'
  printf 'Authorization: token %s\n' "$token" >"$header_file"
  chmod 0600 "$header_file"
}

team_id() {
  local header_file=$1 response
  response=$(
    "$CURL_BIN" --fail --silent --show-error \
      --cacert "$FORGEJO_CA_FILE" \
      --header "@$header_file" \
      "$FORGEJO_URL/api/v1/orgs/$FORGEJO_ORGANIZATION/teams?limit=50"
  )
  TEAM_JSON="$response" TEAM_NAME="$FORGEJO_READER_TEAM" python3 - <<'PY'
import json
import os
import sys

for team in json.loads(os.environ["TEAM_JSON"]):
    if team.get("name") == os.environ["TEAM_NAME"]:
        print(team["id"])
        break
else:
    sys.exit(1)
PY
}

create_reader() {
  local username=$1 email=${2:-"$1@agents.invalid"}
  local credential_file="$FORGEJO_READER_SECRETS_DIR/$username.env"
  local password='' token='' header_file reader_team_id

  install -d -m 0700 "$FORGEJO_READER_SECRETS_DIR"

  if ! user_exists "$username"; then
    password=$(openssl rand -hex 24)
    run_forgejo admin user create \
      --username "$username" \
      --email "$email" \
      --password "$password" \
      --restricted \
      --must-change-password=false >/dev/null
  fi

  header_file=$(mktemp)
  # EXIT too: die/errexit leave without RETURN, and the file holds the sync token.
  trap 'rm -f -- "${header_file:-}"' RETURN EXIT
  make_auth_header "$header_file"
  reader_team_id=$(team_id "$header_file") || die "Readers team not found in $FORGEJO_ORGANIZATION"
  "$CURL_BIN" --fail --silent --show-error \
    --cacert "$FORGEJO_CA_FILE" \
    --header "@$header_file" \
    -X PUT \
    "$FORGEJO_URL/api/v1/teams/$reader_team_id/members/$username" >/dev/null

  if [[ -s "$credential_file" ]]; then
    printf 'Reader %s already exists; access was verified and credentials remain in %s\n' \
      "$username" "$credential_file"
    return
  fi

  token=$(run_forgejo admin user generate-access-token \
    --username "$username" \
    --token-name readonly-clone \
    --raw \
    --scopes read:repository,read:organization,read:user)
  token=${token//$'\r'/}
  token=${token//$'\n'/}
  [[ -n "$token" ]] || die 'Forgejo returned an empty reader token'

  {
    printf 'FORGEJO_URL=%s\n' "$FORGEJO_URL"
    printf 'FORGEJO_USERNAME=%s\n' "$username"
    printf 'FORGEJO_PASSWORD=%s\n' "$password"
    printf 'FORGEJO_TOKEN=%s\n' "$token"
  } >"$credential_file"
  chmod 0600 "$credential_file"
  token=''
  password=''
  printf 'Created read-only account %s; retrieve credentials from %s as root.\n' \
    "$username" "$credential_file"
}

revoke_reader() {
  local username=$1 credential_file="$FORGEJO_READER_SECRETS_DIR/$1.env"
  local listing header_file membership_status
  # Deleting the non-owner reader invalidates all of its passwords and tokens.
  header_file=$(mktemp)
  make_auth_header "$header_file"
  membership_status=$(
    "$CURL_BIN" --silent --show-error \
      --cacert "$FORGEJO_CA_FILE" \
      --header "@$header_file" \
      --output /dev/null \
      --write-out '%{http_code}' \
      -X DELETE \
      "$FORGEJO_URL/api/v1/orgs/$FORGEJO_ORGANIZATION/members/$username"
  ) || {
    rm -f -- "$header_file"
    die "could not remove $username from $FORGEJO_ORGANIZATION"
  }
  rm -f -- "$header_file"
  case "$membership_status" in
    204|404) ;;
    *) die "could not remove $username from $FORGEJO_ORGANIZATION (HTTP $membership_status)" ;;
  esac
  if ! run_forgejo admin user delete --username "$username" >/dev/null 2>&1; then
    listing=$(run_forgejo admin user list 2>/dev/null) ||
      die "could not confirm whether account $username still exists"
    if awk -v wanted="$username" 'NR > 1 && $2 == wanted { found=1 } END { exit !found }' \
        <<<"$listing"; then
      die "could not revoke account $username; credentials were preserved"
    fi
  fi
  listing=$(run_forgejo admin user list 2>/dev/null) ||
    die "could not confirm revocation of account $username"
  if awk -v wanted="$username" 'NR > 1 && $2 == wanted { found=1 } END { exit !found }' \
      <<<"$listing"; then
    die "account $username still exists; credentials were preserved"
  fi
  if [[ -e "$credential_file" ]]; then
    rm -f -- "$credential_file"
  fi
  printf 'Revoked read-only account %s and removed its local credential file.\n' "$username"
}

[[ $# -ge 1 ]] || { usage >&2; exit 2; }
command=$1
shift
case "$command" in
  create)
    [[ $# -ge 1 && $# -le 2 ]] || die 'create requires USERNAME and optional EMAIL'
    validate_username "$1"
    create_reader "$@"
    ;;
  revoke)
    [[ $# -eq 1 ]] || die 'revoke requires USERNAME'
    validate_username "$1"
    revoke_reader "$1"
    ;;
  -h|--help|help)
    usage
    ;;
  *)
    die "unknown command: $command"
    ;;
esac

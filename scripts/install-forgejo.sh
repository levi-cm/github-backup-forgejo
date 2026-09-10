#!/usr/bin/env bash
set -euo pipefail
umask 077

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
PROJECT_ROOT=$(cd -- "$SCRIPT_DIR/.." && pwd)
SETTINGS_FILE=${FORGEJO_INSTALL_CONFIG:-$PROJECT_ROOT/config/forgejo.conf.example}
[[ -r "$SETTINGS_FILE" ]] || { printf 'Missing Forgejo settings: %s\n' "$SETTINGS_FILE" >&2; exit 2; }
# shellcheck source=/dev/null
source "$SETTINGS_FILE"

FORGEJO_BIN=${FORGEJO_BIN:-/usr/local/bin/forgejo}
FORGEJO_RUN_USER=${FORGEJO_RUN_USER:-forgejo}
FORGEJO_WORK_PATH=${FORGEJO_WORK_PATH:-/var/lib/forgejo}
FORGEJO_APP_INI=${FORGEJO_APP_INI:-/etc/forgejo/app.ini}
FORGEJO_TLS_DIR=${FORGEJO_TLS_DIR:-/etc/forgejo/tls}
FORGEJO_SECRETS_FILE=${FORGEJO_SECRETS_FILE:-/etc/forgejo/secrets.env}
FORGEJO_ADMIN_SECRETS_DIR=${FORGEJO_ADMIN_SECRETS_DIR:-/root/.config/forgejo}
FORGEJO_SYNC_TOKEN_FILE=${FORGEJO_SYNC_TOKEN_FILE:-/etc/github-backup-forgejo/forgejo-sync.token}
FORGEJO_CA_FILE=${FORGEJO_CA_FILE:-/etc/github-backup-forgejo/forgejo-ca.crt}
CURL_BIN=${CURL_BIN:-/usr/bin/curl}

usage() {
  cat <<'EOF'
Usage: install-forgejo.sh [--public-host HOST]
       install-forgejo.sh --render-app-ini [--public-host HOST]
       install-forgejo.sh --render-firewall

Installs the pinned Forgejo release, an isolated HTTPS/SQLite service, a local
CA, LAN-only firewall rule, private mirror organization, synchronization token,
and five-minute synchronization timer. Bootstrap secrets remain in root-only
files and are never printed.
EOF
}

die() {
  printf 'install-forgejo: %s\n' "$*" >&2
  exit 2
}

public_host_override=''
render_only=0
render_firewall_only=0
while (($#)); do
  case "$1" in
    --public-host)
      [[ $# -ge 2 ]] || die '--public-host requires a value'
      public_host_override=$2
      shift 2
      ;;
    --render-app-ini)
      render_only=1
      shift
      ;;
    --render-firewall)
      render_firewall_only=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *) die "unknown option: $1" ;;
  esac
done

detect_public_host() {
  if [[ -n "$public_host_override" ]]; then
    printf '%s\n' "$public_host_override"
  elif [[ -n "${FORGEJO_PUBLIC_HOST:-}" ]]; then
    printf '%s\n' "$FORGEJO_PUBLIC_HOST"
  else
    ip -4 -o address show scope global |
      awk '!/ lo / { split($4, address, "/"); print address[1]; exit }'
  fi
}

render_app_ini() {
  local public_host=$1 secret_key=$2 internal_token=$3 lfs_jwt_secret=$4 oauth2_jwt_secret=$5
  cat <<EOF
APP_NAME = GitHub Backup
RUN_USER = $FORGEJO_RUN_USER
RUN_MODE = prod
WORK_PATH = $FORGEJO_WORK_PATH

[server]
PROTOCOL = https
DOMAIN = $public_host
HTTP_ADDR = 0.0.0.0
HTTP_PORT = $FORGEJO_PORT
ROOT_URL = https://$public_host:$FORGEJO_PORT/
CERT_FILE = $FORGEJO_TLS_DIR/server.crt
KEY_FILE = $FORGEJO_TLS_DIR/server.key
DISABLE_SSH = true
START_SSH_SERVER = false
OFFLINE_MODE = true
LFS_START_SERVER = true
LFS_JWT_SECRET = $lfs_jwt_secret

[database]
DB_TYPE = sqlite3
PATH = $FORGEJO_WORK_PATH/data/forgejo.db
SQLITE_JOURNAL_MODE = WAL

[security]
INSTALL_LOCK = true
SECRET_KEY = $secret_key
INTERNAL_TOKEN = $internal_token
MIN_PASSWORD_LENGTH = 6
PASSWORD_HASH_ALGO = pbkdf2_hi
DISABLE_GIT_HOOKS = true
DISABLE_WEBHOOKS = true

[service]
DISABLE_REGISTRATION = true
SHOW_REGISTRATION_BUTTON = false
REQUIRE_SIGNIN_VIEW = true
ENABLE_BASIC_AUTHENTICATION = true
ENABLE_INTERNAL_SIGNIN = true
DEFAULT_PRIVATE = private
DEFAULT_ALLOW_CREATE_ORGANIZATION = false
DEFAULT_USER_IS_RESTRICTED = true
DEFAULT_USER_VISIBILITY = private
DEFAULT_ORG_VISIBILITY = private
ENABLE_USER_HEATMAP = false

[repository]
ROOT = $FORGEJO_WORK_PATH/data/forgejo-repositories
FORCE_PRIVATE = true
MAX_CREATION_LIMIT = 0
DEFAULT_PRIVATE = private
ENABLE_PUSH_CREATE_USER = false
ENABLE_PUSH_CREATE_ORG = false
DISABLE_MIGRATIONS = true
DISABLE_FORKS = true
DISABLE_STARS = true
DISABLED_REPO_UNITS = repo.issues,repo.ext_issues,repo.pulls,repo.wiki,repo.ext_wiki,repo.projects,repo.packages,repo.actions
DEFAULT_REPO_UNITS = repo.code
DEFAULT_MIRROR_REPO_UNITS = repo.code

[repository.upload]
ENABLED = false

[attachment]
ENABLED = false

[packages]
ENABLED = false

[actions]
ENABLED = false

[api]
ENABLE_SWAGGER = false

[admin]
DISABLE_REGULAR_ORG_CREATION = true
USER_DISABLED_FEATURES = deletion,manage_ssh_keys,manage_gpg_keys

[openid]
ENABLE_OPENID_SIGNIN = false
ENABLE_OPENID_SIGNUP = false

[oauth2]
JWT_SECRET = $oauth2_jwt_secret

[oauth2_client]
ENABLE_AUTO_REGISTRATION = false

[federation]
ENABLED = false

[mailer]
ENABLED = false

[webhook]
# The reserved .invalid name prevents every webhook delivery.
ALLOWED_HOST_LIST = webhooks-disabled.invalid

[session]
COOKIE_SECURE = true

[log]
MODE = console
LEVEL = Info
ROOT_PATH = /var/log/forgejo
EOF
}

render_firewall() {
  cat <<EOF
destroy table inet forgejo_guard
table inet forgejo_guard {
  chain inbound {
    type filter hook input priority filter; policy accept;
    iifname "lo" tcp dport $FORGEJO_PORT accept
    ip saddr { $FORGEJO_PRIVATE_IPV4_CIDRS } tcp dport $FORGEJO_PORT accept
    tcp dport $FORGEJO_PORT reject with tcp reset
  }
}
EOF
}

if ((render_firewall_only)); then
  render_firewall
  exit 0
fi

PUBLIC_HOST=$(detect_public_host)
[[ -n "$PUBLIC_HOST" ]] || die 'could not determine a public IPv4 address; use --public-host'
[[ "$PUBLIC_HOST" != *$'\n'* ]] || die 'public host must be a single hostname or address'

if ((render_only)); then
  render_app_ini "$PUBLIC_HOST" render-only-secret render-only-token render-only-lfs-secret \
    render-only-oauth2-jwt-secret
  exit 0
fi

[[ $(id -u) -eq 0 ]] || die 'must run as root'

install_dependencies() {
  local missing=() command_name
  for command_name in curl gpg openssl git git-lfs nft python3 runuser; do
    command -v "$command_name" >/dev/null 2>&1 || missing+=("$command_name")
  done
  if ((${#missing[@]})); then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update
    apt-get install -y ca-certificates curl gnupg openssl git git-lfs nftables python3 util-linux
  fi
}

install_verified_binary() {
  local installed_version='' temp_dir binary_name release_url actual_fingerprint
  if [[ -x "$FORGEJO_BIN" ]]; then
    installed_version=$($FORGEJO_BIN --version 2>/dev/null || true)
  fi
  [[ "$installed_version" == *"$FORGEJO_VERSION"* ]] && return

  temp_dir=$(mktemp -d)
  trap 'rm -rf -- "$temp_dir"' RETURN
  binary_name="forgejo-$FORGEJO_VERSION-linux-$FORGEJO_ARCH"
  release_url="$FORGEJO_RELEASE_BASE_URL/v$FORGEJO_VERSION"
  "$CURL_BIN" --fail --location --silent --show-error \
    "$release_url/$binary_name" -o "$temp_dir/$binary_name"
  "$CURL_BIN" --fail --location --silent --show-error \
    "$release_url/$binary_name.sha256" -o "$temp_dir/$binary_name.sha256"
  "$CURL_BIN" --fail --location --silent --show-error \
    "$release_url/$binary_name.asc" -o "$temp_dir/$binary_name.asc"

  grep -Fxq "$FORGEJO_SHA256  $binary_name" "$temp_dir/$binary_name.sha256" ||
    die 'release SHA256 manifest does not contain the pinned digest'
  (
    cd -- "$temp_dir"
    sha256sum --check --status "$binary_name.sha256"
  ) || die 'Forgejo binary failed SHA256 verification'

  export GNUPGHOME="$temp_dir/gnupg"
  install -d -m 0700 "$GNUPGHOME"
  gpg --batch --keyserver hkps://keys.openpgp.org \
    --recv-keys "$FORGEJO_SIGNING_FINGERPRINT" >/dev/null 2>&1 ||
    die 'could not retrieve the Forgejo release signing key'
  actual_fingerprint=$(gpg --batch --with-colons --fingerprint \
    "$FORGEJO_SIGNING_FINGERPRINT" | awk -F: '$1 == "fpr" { print $10; exit }')
  [[ "$actual_fingerprint" == "$FORGEJO_SIGNING_FINGERPRINT" ]] ||
    die 'Forgejo signing-key fingerprint mismatch'
  gpg --batch --verify "$temp_dir/$binary_name.asc" "$temp_dir/$binary_name" \
    >/dev/null 2>&1 || die 'Forgejo binary signature verification failed'
  install -o root -g root -m 0755 "$temp_dir/$binary_name" "$FORGEJO_BIN"
}

ensure_service_layout() {
  getent group "$FORGEJO_RUN_USER" >/dev/null || groupadd --system "$FORGEJO_RUN_USER"
  id "$FORGEJO_RUN_USER" >/dev/null 2>&1 ||
    useradd --system --gid "$FORGEJO_RUN_USER" --home-dir "$FORGEJO_WORK_PATH" \
      --shell /usr/sbin/nologin "$FORGEJO_RUN_USER"
  install -d -o "$FORGEJO_RUN_USER" -g "$FORGEJO_RUN_USER" -m 0750 \
    "$FORGEJO_WORK_PATH" "$FORGEJO_WORK_PATH/data" /var/log/forgejo
  install -d -o root -g "$FORGEJO_RUN_USER" -m 0750 /etc/forgejo "$FORGEJO_TLS_DIR"
  install -d -o root -g root -m 0755 /etc/github-backup-forgejo
  install -d -o root -g root -m 0700 "$FORGEJO_ADMIN_SECRETS_DIR" \
    "$FORGEJO_ADMIN_SECRETS_DIR/readers"
}

ca_is_current() {
  local ca_certificate_public ca_key_public
  [[ -s "$FORGEJO_TLS_DIR/ca.key" && -s "$FORGEJO_TLS_DIR/ca.crt" ]] || return 1
  openssl x509 -checkend 2592000 -noout \
    -in "$FORGEJO_TLS_DIR/ca.crt" >/dev/null 2>&1 || return 1
  openssl x509 -in "$FORGEJO_TLS_DIR/ca.crt" -noout -ext basicConstraints 2>/dev/null |
    grep -q 'CA:TRUE' || return 1
  openssl x509 -in "$FORGEJO_TLS_DIR/ca.crt" -noout -ext keyUsage 2>/dev/null |
    grep -q 'Certificate Sign' || return 1
  ca_certificate_public=$(openssl x509 -pubkey -noout \
    -in "$FORGEJO_TLS_DIR/ca.crt") || return 1
  ca_key_public=$(openssl pkey -pubout -in "$FORGEJO_TLS_DIR/ca.key") || return 1
  [[ "$ca_certificate_public" == "$ca_key_public" ]]
}

certificate_is_current() {
  local public_host=$1 certificate_public key_public
  [[ -s "$FORGEJO_TLS_DIR/server.crt" && -s "$FORGEJO_TLS_DIR/server.key" ]] || return 1
  openssl x509 -checkend 2592000 -noout \
    -in "$FORGEJO_TLS_DIR/server.crt" >/dev/null 2>&1 || return 1
  openssl verify -CAfile "$FORGEJO_TLS_DIR/ca.crt" \
    "$FORGEJO_TLS_DIR/server.crt" >/dev/null 2>&1 || return 1
  if [[ "$public_host" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
    openssl x509 -checkip "$public_host" -noout \
      -in "$FORGEJO_TLS_DIR/server.crt" >/dev/null 2>&1 || return 1
  else
    openssl x509 -checkhost "$public_host" -noout \
      -in "$FORGEJO_TLS_DIR/server.crt" >/dev/null 2>&1 || return 1
  fi
  certificate_public=$(openssl x509 -pubkey -noout \
    -in "$FORGEJO_TLS_DIR/server.crt") || return 1
  key_public=$(openssl pkey -pubout -in "$FORGEJO_TLS_DIR/server.key") || return 1
  [[ "$certificate_public" == "$key_public" ]]
}

ensure_tls() {
  local extension_file request_file host_name
  host_name=$(hostname --fqdn 2>/dev/null || hostname)
  if ! ca_is_current; then
    openssl req -x509 -newkey rsa:3072 -nodes -sha256 -days 3650 \
      -subj '/CN=GitHub Backup Local CA' \
      -addext 'basicConstraints=critical,CA:TRUE' \
      -addext 'keyUsage=critical,keyCertSign,cRLSign' \
      -addext 'subjectKeyIdentifier=hash' \
      -keyout "$FORGEJO_TLS_DIR/ca.key" \
      -out "$FORGEJO_TLS_DIR/ca.crt" >/dev/null 2>&1
  fi
  ca_is_current || die 'Forgejo CA certificate is invalid'

  if ! certificate_is_current "$PUBLIC_HOST"; then
    extension_file=$(mktemp)
    request_file=$(mktemp)
    trap 'rm -f -- "$extension_file" "$request_file"' RETURN
    cat >"$extension_file" <<EOF
subjectAltName=IP:127.0.0.1,IP:$PUBLIC_HOST,DNS:$host_name,DNS:github-backup
basicConstraints=critical,CA:FALSE
extendedKeyUsage=serverAuth
keyUsage=digitalSignature,keyEncipherment
EOF
    openssl req -new -newkey rsa:3072 -nodes -sha256 \
      -subj "/CN=$PUBLIC_HOST" \
      -keyout "$FORGEJO_TLS_DIR/server.key" \
      -out "$request_file" >/dev/null 2>&1
    openssl x509 -req -sha256 -days 365 \
      -in "$request_file" \
      -CA "$FORGEJO_TLS_DIR/ca.crt" \
      -CAkey "$FORGEJO_TLS_DIR/ca.key" \
      -CAcreateserial \
      -extfile "$extension_file" \
      -out "$FORGEJO_TLS_DIR/server.crt" >/dev/null 2>&1
  fi
  chown root:root "$FORGEJO_TLS_DIR/ca.key"
  chmod 0600 "$FORGEJO_TLS_DIR/ca.key"
  chown root:"$FORGEJO_RUN_USER" "$FORGEJO_TLS_DIR/server.key" "$FORGEJO_TLS_DIR/server.crt"
  chmod 0640 "$FORGEJO_TLS_DIR/server.key" "$FORGEJO_TLS_DIR/server.crt"
  install -o root -g root -m 0644 "$FORGEJO_TLS_DIR/ca.crt" "$FORGEJO_CA_FILE"
}

ensure_application_config() {
  local secret_key internal_token lfs_jwt_secret oauth2_jwt_secret app_ini_temp secrets_temp
  if [[ ! -s "$FORGEJO_SECRETS_FILE" ]]; then
    secret_key=$("$FORGEJO_BIN" generate secret SECRET_KEY)
    internal_token=$("$FORGEJO_BIN" generate secret INTERNAL_TOKEN)
    lfs_jwt_secret=$("$FORGEJO_BIN" generate secret LFS_JWT_SECRET)
    oauth2_jwt_secret=$("$FORGEJO_BIN" generate secret JWT_SECRET)
    {
      printf 'FORGEJO_SECRET_KEY=%s\n' "$secret_key"
      printf 'FORGEJO_INTERNAL_TOKEN=%s\n' "$internal_token"
      printf 'FORGEJO_LFS_JWT_SECRET=%s\n' "$lfs_jwt_secret"
      printf 'FORGEJO_OAUTH2_JWT_SECRET=%s\n' "$oauth2_jwt_secret"
    } >"$FORGEJO_SECRETS_FILE"
  fi
  lfs_jwt_secret=$(awk -F= '$1 == "FORGEJO_LFS_JWT_SECRET" { sub(/^[^=]*=/, ""); print; exit }' \
    "$FORGEJO_SECRETS_FILE")
  if [[ ! "$lfs_jwt_secret" =~ ^[A-Za-z0-9_-]{43}$ ]]; then
    lfs_jwt_secret=$("$FORGEJO_BIN" generate secret LFS_JWT_SECRET)
    [[ "$lfs_jwt_secret" =~ ^[A-Za-z0-9_-]{43}$ ]] ||
      die 'Forgejo generated an invalid LFS JWT secret'
    secrets_temp=$(mktemp)
    awk '$0 !~ /^FORGEJO_LFS_JWT_SECRET=/' "$FORGEJO_SECRETS_FILE" >"$secrets_temp"
    printf 'FORGEJO_LFS_JWT_SECRET=%s\n' "$lfs_jwt_secret" >>"$secrets_temp"
    install -o root -g "$FORGEJO_RUN_USER" -m 0640 "$secrets_temp" "$FORGEJO_SECRETS_FILE"
    rm -f -- "$secrets_temp"
  fi
  oauth2_jwt_secret=$(awk -F= '$1 == "FORGEJO_OAUTH2_JWT_SECRET" { sub(/^[^=]*=/, ""); print; exit }' \
    "$FORGEJO_SECRETS_FILE")
  if [[ ! "$oauth2_jwt_secret" =~ ^[A-Za-z0-9_-]{43}$ ]]; then
    oauth2_jwt_secret=$("$FORGEJO_BIN" generate secret JWT_SECRET)
    [[ "$oauth2_jwt_secret" =~ ^[A-Za-z0-9_-]{43}$ ]] ||
      die 'Forgejo generated an invalid OAuth2 JWT secret'
    secrets_temp=$(mktemp)
    awk '$0 !~ /^FORGEJO_OAUTH2_JWT_SECRET=/' "$FORGEJO_SECRETS_FILE" >"$secrets_temp"
    printf 'FORGEJO_OAUTH2_JWT_SECRET=%s\n' "$oauth2_jwt_secret" >>"$secrets_temp"
    install -o root -g "$FORGEJO_RUN_USER" -m 0640 "$secrets_temp" "$FORGEJO_SECRETS_FILE"
    rm -f -- "$secrets_temp"
  fi
  chown root:"$FORGEJO_RUN_USER" "$FORGEJO_SECRETS_FILE"
  chmod 0640 "$FORGEJO_SECRETS_FILE"
  # shellcheck source=/dev/null
  source "$FORGEJO_SECRETS_FILE"
  app_ini_temp=$(mktemp)
  trap 'rm -f -- "$app_ini_temp"' RETURN
  render_app_ini "$PUBLIC_HOST" "$FORGEJO_SECRET_KEY" \
    "$FORGEJO_INTERNAL_TOKEN" "$FORGEJO_LFS_JWT_SECRET" \
    "$FORGEJO_OAUTH2_JWT_SECRET" >"$app_ini_temp"
  install -o root -g "$FORGEJO_RUN_USER" -m 0640 "$app_ini_temp" "$FORGEJO_APP_INI"
}

install_systemd_units() {
  install -o root -g root -m 0644 "$PROJECT_ROOT/systemd/forgejo.service" \
    /etc/systemd/system/forgejo.service
  install -o root -g root -m 0644 "$PROJECT_ROOT/systemd/github-forgejo-sync.service" \
    /etc/systemd/system/github-forgejo-sync.service
  install -o root -g root -m 0644 "$PROJECT_ROOT/systemd/github-forgejo-sync.timer" \
    /etc/systemd/system/github-forgejo-sync.timer
}

configure_firewall() {
  render_firewall >/etc/forgejo/firewall.nft
  chmod 0644 /etc/forgejo/firewall.nft
  cat >/etc/systemd/system/forgejo-firewall.service <<'EOF'
[Unit]
Description=LAN-only firewall for Forgejo
Before=forgejo.service

[Service]
Type=oneshot
RemainAfterExit=true
ExecStart=/usr/sbin/nft --file /etc/forgejo/firewall.nft
ExecReload=/usr/sbin/nft --file /etc/forgejo/firewall.nft

[Install]
WantedBy=multi-user.target
EOF
  chmod 0644 /etc/systemd/system/forgejo-firewall.service
  systemctl daemon-reload
  systemctl enable forgejo-firewall.service >/dev/null
  systemctl reload-or-restart forgejo-firewall.service
}

run_forgejo() {
  runuser -u "$FORGEJO_RUN_USER" -- \
    "$FORGEJO_BIN" --work-path "$FORGEJO_WORK_PATH" --config "$FORGEJO_APP_INI" "$@"
}

user_exists() {
  run_forgejo admin user list 2>/dev/null |
    awk -v wanted="$1" 'NR > 1 && $2 == wanted { found=1 } END { exit !found }'
}

create_bootstrap_user() {
  local username=$1 email=$2 role=$3 credential_file=$4 password
  if user_exists "$username"; then
    return
  fi
  password=$(openssl rand -hex 24)
  if [[ "$role" == admin ]]; then
    run_forgejo admin user create --username "$username" --email "$email" \
      --password "$password" --admin --must-change-password=false >/dev/null
  else
    run_forgejo admin user create --username "$username" --email "$email" \
      --password "$password" --restricted --must-change-password=false >/dev/null
  fi
  {
    printf 'FORGEJO_URL=https://%s:%s\n' "$PUBLIC_HOST" "$FORGEJO_PORT"
    printf 'FORGEJO_USERNAME=%s\n' "$username"
    printf 'FORGEJO_PASSWORD=%s\n' "$password"
  } >"$credential_file"
  chmod 0600 "$credential_file"
  password=''
}

generate_token_if_missing() {
  local username=$1 token_name=$2 scopes=$3 destination=$4 temp_token
  token_is_valid "$destination" "$username" && return
  temp_token=$(mktemp)
  trap 'rm -f -- "$temp_token"' RETURN
  run_forgejo admin user generate-access-token --username "$username" \
    --token-name "$token_name-$(date +%s%N)" --raw --scopes "$scopes" >"$temp_token"
  [[ -s "$temp_token" ]] || die "Forgejo returned an empty token for $username"
  install -o root -g root -m 0400 "$temp_token" "$destination"
}

make_auth_header() {
  local token_file=$1 header_file=$2 token
  IFS= read -r token <"$token_file"
  [[ -n "$token" ]] || die "empty token file: $token_file"
  printf 'Authorization: token %s\n' "$token" >"$header_file"
  chmod 0600 "$header_file"
}

token_is_valid() (
  local token_file=$1 expected_username=$2 header_file response
  [[ -s "$token_file" ]] || return 1
  header_file=$(mktemp)
  trap 'rm -f -- "$header_file"' EXIT
  make_auth_header "$token_file" "$header_file"
  response=$(
    "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
      --header "@$header_file" \
      "https://127.0.0.1:$FORGEJO_PORT/api/v1/user"
  ) || return 1
  TOKEN_JSON="$response" EXPECTED_USERNAME="$expected_username" python3 - <<'PY'
import json
import os
import sys

try:
    valid = json.loads(os.environ["TOKEN_JSON"]).get("login") == os.environ["EXPECTED_USERNAME"]
except (json.JSONDecodeError, AttributeError):
    valid = False
sys.exit(0 if valid else 1)
PY
)

wait_for_forgejo() {
  local attempt
  for attempt in $(seq 1 60); do
    if "$CURL_BIN" --fail --silent --cacert "$FORGEJO_CA_FILE" \
      https://127.0.0.1:"$FORGEJO_PORT"/api/healthz >/dev/null 2>&1; then
      return
    fi
    sleep 1
  done
  die 'Forgejo did not become healthy within 60 seconds'
}

ensure_sync_admin() {
  local admin_header
  admin_header=$(mktemp)
  trap 'rm -f -- "$admin_header"' RETURN
  make_auth_header "$FORGEJO_ADMIN_SECRETS_DIR/admin.token" "$admin_header"
  "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
    --header "@$admin_header" --header 'Content-Type: application/json' \
    --request PATCH \
    --data-binary '{"admin":true,"restricted":false,"allow_create_organization":true,"max_repo_creation":-1}' \
    "https://127.0.0.1:$FORGEJO_PORT/api/v1/admin/users/forgejo-sync" \
    >/dev/null
}

ensure_private_organization_and_team() {
  local admin_header sync_header teams_json team_id
  admin_header=$(mktemp)
  sync_header=$(mktemp)
  trap 'rm -f -- "$admin_header" "$sync_header"' RETURN
  make_auth_header "$FORGEJO_ADMIN_SECRETS_DIR/admin.token" "$admin_header"
  make_auth_header "$FORGEJO_SYNC_TOKEN_FILE" "$sync_header"

  if ! "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
      --header "@$admin_header" \
      "https://127.0.0.1:$FORGEJO_PORT/api/v1/orgs/$FORGEJO_ORGANIZATION" \
      >/dev/null 2>&1; then
    "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
      --header "@$admin_header" --header 'Content-Type: application/json' \
      --request POST \
      --data-binary "{\"username\":\"$FORGEJO_ORGANIZATION\",\"full_name\":\"GitHub Backup Mirrors\",\"visibility\":\"private\",\"repo_admin_change_team_access\":false}" \
      "https://127.0.0.1:$FORGEJO_PORT/api/v1/admin/users/forgejo-sync/orgs" \
      >/dev/null
  fi

  "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
    --header "@$admin_header" --header 'Content-Type: application/json' \
    --request PATCH \
    --data-binary "{\"name\":\"$FORGEJO_ORGANIZATION\",\"visibility\":\"private\",\"max_repo_creation\":-1,\"repo_admin_change_team_access\":false}" \
    "https://127.0.0.1:$FORGEJO_PORT/api/v1/orgs/$FORGEJO_ORGANIZATION" \
    >/dev/null

  load_team_id() {
    teams_json=$(
      "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
        --header "@$sync_header" \
        "https://127.0.0.1:$FORGEJO_PORT/api/v1/orgs/$FORGEJO_ORGANIZATION/teams?limit=50"
    )
    team_id=$(TEAMS_JSON="$teams_json" TEAM_NAME="$FORGEJO_READER_TEAM" python3 - <<'PY'
import json
import os

for team in json.loads(os.environ["TEAMS_JSON"]):
    if team.get("name") == os.environ["TEAM_NAME"]:
        print(team["id"])
        break
PY
  )
  }

  load_team_id
  if [[ -z "$team_id" ]]; then
    "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
      --header "@$sync_header" --header 'Content-Type: application/json' \
      --request POST \
      --data-binary "{\"name\":\"$FORGEJO_READER_TEAM\",\"description\":\"Read-only access to every backed-up repository\",\"permission\":\"read\",\"includes_all_repositories\":true,\"can_create_org_repo\":false,\"units\":[\"repo.code\"]}" \
      "https://127.0.0.1:$FORGEJO_PORT/api/v1/orgs/$FORGEJO_ORGANIZATION/teams" \
      >/dev/null
    load_team_id
  fi
  [[ -n "$team_id" ]] || die "read-only team $FORGEJO_READER_TEAM was not found"
  "$CURL_BIN" --fail --silent --show-error --cacert "$FORGEJO_CA_FILE" \
    --header "@$admin_header" \
    --request PUT \
    "https://127.0.0.1:$FORGEJO_PORT/api/v1/teams/$team_id/members/$FORGEJO_ADMIN_USERNAME" \
    >/dev/null
}

install_dependencies
install_verified_binary
ensure_service_layout
ensure_tls
ensure_application_config
install_systemd_units
systemctl daemon-reload
configure_firewall
systemctl enable forgejo.service >/dev/null
systemctl restart forgejo.service
wait_for_forgejo

create_bootstrap_user "$FORGEJO_ADMIN_USERNAME" "$FORGEJO_ADMIN_USERNAME@localhost" admin \
  "$FORGEJO_ADMIN_SECRETS_DIR/admin-credentials.env"
create_bootstrap_user forgejo-sync forgejo-sync@localhost admin \
  "$FORGEJO_ADMIN_SECRETS_DIR/sync-credentials.env"
generate_token_if_missing "$FORGEJO_ADMIN_USERNAME" bootstrap-admin \
  write:admin,write:organization,write:repository,read:user \
  "$FORGEJO_ADMIN_SECRETS_DIR/admin.token"
ensure_sync_admin
generate_token_if_missing forgejo-sync local-mirror-sync \
  write:organization,write:repository,read:user "$FORGEJO_SYNC_TOKEN_FILE"
ensure_private_organization_and_team

systemctl enable --now github-forgejo-sync.timer >/dev/null
printf 'Forgejo is installed at https://%s:%s/.\n' "$PUBLIC_HOST" "$FORGEJO_PORT"
printf 'Bootstrap credentials are root-only under %s.\n' "$FORGEJO_ADMIN_SECRETS_DIR"

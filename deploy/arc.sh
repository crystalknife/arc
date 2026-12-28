#!/usr/bin/env bash
# Run ARC on one machine with Docker. docs/SELF-HOSTING.md explains each command.
set -euo pipefail
# Git Bash must not rewrite paths that are meant for the containers.
export MSYS_NO_PATHCONV=1

DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && { pwd -W 2>/dev/null || pwd; })
ENV_FILE=${ARC_ENV_FILE:-$DIR/.env}
# Everything ARC keeps outside Docker lives next to the settings.
HOME_DIR=$(dirname "$ENV_FILE")
BACKUPS=$HOME_DIR/backups
RELEASE=$HOME_DIR/release
PROJECT=${COMPOSE_PROJECT_NAME:-arc-selfhost}
REGISTRY=ghcr.io/crystalknife
export ARC_ENV_FILE=$ENV_FILE

usage() {
    cat <<'EOF'
Usage: deploy/arc.sh <command>
  setup [--domain NAME] [--admin-email EMAIL] [--google-client-id ID]
        [--provider workers_ai|openrouter] [--cloudflare-account-id ID] [--llm-model NAME]
        [--http-port N] [--https-port N] [--version X.Y.Z]
  update [--version X.Y.Z]     back up, switch to the new version, go back if it does not start
  rollback [--yes]             return to the version and data from before the last update
  backup                       write a checked backup to deploy/backups
  restore FILE [--yes]         replace all data with a backup
  company add NAME EMAIL       create a company and its administrator
  company remove ID [--yes]    delete a company and its data, after a backup
  status                       address, version, latest backup and containers
Secrets are asked for, or read from GOOGLE_CLIENT_SECRET, CLOUDFLARE_AI_TOKEN,
OPENROUTER_API_KEY and OPENAI_API_KEY. They are never taken as options.
EOF
}

say() { printf '%s\n' "$*"; }
die() { printf '%s\n' "$*" >&2; exit 1; }

# Reads KEY='value'. The files are never run as shell code.
setting() {
    sed -n "s/^$2=//p" "$1" 2>/dev/null | tail -n 1 | tr -d '\r' | sed "s/^['\"]//; s/['\"]\$//" || true
}

compose() { docker compose --env-file "$ENV_FILE" -f "$DIR/compose.yml" "$@"; }

# Never builds: a missing old image must fail, not be rebuilt from newer code.
up() { compose up -d --no-build --wait --wait-timeout "${ARC_HEALTH_TIMEOUT:-600}" "$@"; }

use_images() { export ARC_IMAGE=$1 ARC_WEB_IMAGE=$2; }

load_release() {
    [ -f "$RELEASE" ] || return 1
    use_images "$(setting "$RELEASE" current_app)" "$(setting "$RELEASE" current_web)"
}

# current app, current web, then previous app, web and backup file name
write_release() {
    printf "current_app='%s'\ncurrent_web='%s'\nprevious_app='%s'\nprevious_web='%s'\nprevious_backup='%s'\n" \
        "$1" "$2" "${3:-}" "${4:-}" "${5:-}" >"$RELEASE"
}

# A published version when one is named, otherwise a build of this checkout.
make_images() {
    if [ -n "$1" ]; then
        use_images "$REGISTRY/arc:${1#v}" "$REGISTRY/arc-web:${1#v}"
        compose pull arc web
    else
        local tag
        tag=$(date -u +%Y%m%d-%H%M%S)
        use_images "$PROJECT:$tag" "$PROJECT-web:$tag"
        compose build arc web
    fi
}

need_docker() {
    command -v docker >/dev/null || die "Docker is not installed. Get it from https://docs.docker.com/get-docker/"
    docker compose version >/dev/null 2>&1 || die "Docker Compose v2 is missing. Update Docker."
    docker info >/dev/null 2>&1 || die "Docker is not running, or this user may not use it."
}

require_setup() {
    need_docker
    if [ ! -f "$ENV_FILE" ] || ! load_release; then die "Not set up yet. Run: deploy/arc.sh setup"; fi
}

# One command at a time: a backup from cron must not run into an update.
lock() {
    mkdir "$HOME_DIR/.lock" 2>/dev/null ||
        die "Another arc.sh command is running. If none is, remove $HOME_DIR/.lock"
    trap on_exit EXIT
}

# Set while an update is switching versions, so that any way out of it goes back.
SWITCHING=''
on_exit() {
    local code=$?
    if [ -n "$SWITCHING" ]; then
        SWITCHING=''
        go_back
        code=1
    fi
    rmdir "$HOME_DIR/.lock"
    exit "$code"
}

# chmod does nothing on Windows drives; icacls does.
owner_only() {
    chmod go-rwx "$1"
    if command -v icacls >/dev/null; then
        local grant=F
        [ -d "$1" ] && grant='(OI)(CI)F'
        icacls "$1" /inheritance:r /grant:r "$USERNAME:$grant" >/dev/null
    fi
}

random_hex() { od -An -tx1 -N"$1" /dev/urandom | tr -d ' \n'; }

port_free() { ! (exec 3<>"/dev/tcp/127.0.0.1/$1") 2>/dev/null; }

# ask VARIABLE "question" [secret]
ask() {
    if [ -z "${!1:-}" ]; then
        [ -t 0 ] || die "Missing: $2"
        if [ "${3:-}" = secret ]; then
            read -rsp "$2: " "$1"
            echo >&2
        else
            read -rp "$2: " "$1"
        fi
    fi
    [ -n "${!1}" ] || die "Missing: $2"
    case ${!1} in
    *\'* | *$'\n'* | *$'\r'*) die "$2 may not contain quotes or line breaks." ;;
    esac
}

line() { printf "%s='%s'\n" "$1" "$2"; }

cmd_setup() {
    local domain='' email='' google_id='' provider='' account='' model='' http=80 https=443
    local version='' settings_given=''
    while [ $# -gt 0 ]; do
        [ $# -ge 2 ] || die "$1 needs a value."
        case $1 in
        --domain) domain=$2 ;;
        --admin-email) email=$2 ;;
        --google-client-id) google_id=$2 ;;
        --provider) provider=$2 ;;
        --cloudflare-account-id) account=$2 ;;
        --llm-model) model=$2 ;;
        --http-port) http=$2 ;;
        --https-port) https=$2 ;;
        --version) version=$2 ;;
        *) die "Unknown option: $1" ;;
        esac
        [ "$1" = --version ] || settings_given=1
        shift 2
    done
    need_docker

    local new='' running=''
    if [ -f "$ENV_FILE" ]; then
        [ -z "$settings_given" ] ||
            die "$ENV_FILE exists and setup never overwrites it. Edit it, then run: deploy/arc.sh update"
        say "Using the settings in $ENV_FILE."
        http=$(setting "$ENV_FILE" ARC_HTTP_PORT)
        https=$(setting "$ENV_FILE" ARC_HTTPS_PORT)
        if load_release; then running=$(compose ps -q --status running web); fi
    else
        new=1
        ask domain "Domain name (localhost to try it on this computer)"
        [[ $domain == localhost || $domain =~ ^[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$ ]] ||
            die "Not a domain name: $domain"
        [[ $http =~ ^[0-9]+$ && $https =~ ^[0-9]+$ ]] || die "A port must be a number."
        [ "$domain" = localhost ] && https=''
    fi
    if [ -z "$running" ]; then
        local port
        for port in $http $https; do
            port_free "$port" || die "Port $port is already in use. Stop what uses it, or choose another port."
        done
    fi
    [ -z "$new" ] || write_settings

    lock
    if ! load_release; then
        make_images "$version"
        write_release "$ARC_IMAGE" "$ARC_WEB_IMAGE"
    fi
    if ! up; then
        compose logs --no-color --tail 40 arc web postgres >&2 || true
        die "ARC did not start. See 'When it does not start' in docs/SELF-HOSTING.md."
    fi
    say "ARC is running at $(setting "$ENV_FILE" FRONTEND_URL)"
    say "Sign in with Google as $(setting "$ENV_FILE" PLATFORM_ADMIN_EMAIL)."
    say "Google must list this redirect URI: $(setting "$ENV_FILE" GOOGLE_REDIRECT_URI)"
}

# Uses the variables of cmd_setup.
write_settings() {
    local site bind url
    if [ "$domain" = localhost ]; then
        site=:80 bind=127.0.0.1 url=http://localhost
        [ "$http" = 80 ] || url=$url:$http
    else
        site=$domain bind=0.0.0.0 url=https://$domain
        [ "$https" = 443 ] || url=$url:$https
    fi

    ask email "Email of the first administrator (a Google account)"
    [[ $email =~ ^[^[:space:]@]+@[^[:space:]@]+\.[^[:space:]@]+$ ]] || die "Not an email address: $email"
    ask google_id "Google OAuth client id"
    ask GOOGLE_CLIENT_SECRET "Google OAuth client secret" secret
    ask provider "Model provider (workers_ai or openrouter)"
    case $provider in
    workers_ai)
        ask account "Cloudflare account id"
        ask CLOUDFLARE_AI_TOKEN "Cloudflare Workers AI token" secret
        ;;
    openrouter)
        ask model "OpenRouter model name"
        ask OPENROUTER_API_KEY "OpenRouter API key" secret
        ask OPENAI_API_KEY "OpenAI API key (for document search)" secret
        ;;
    *) die "The provider must be workers_ai or openrouter." ;;
    esac

    (
        umask 077
        {
            echo "# Written by deploy/arc.sh setup. Holds secrets: never commit it, and keep a safe copy."
            line ARC_SITE "$site"
            line ARC_BIND "$bind"
            line ARC_HTTP_PORT "$http"
            line ARC_HTTPS_PORT "$https"
            line FRONTEND_URL "$url"
            line ARC_DB_PASSWORD "$(random_hex 24)"
            line JWT_SECRET "$(random_hex 32)"
            line CONNECTOR_ENCRYPTION_KEY "$(head -c 32 /dev/urandom | base64)"
            line CONNECTOR_PROVIDER_MODE live
            line CONNECTOR_REDIRECT_URI "$url/api/auth/connectors/callback"
            line PLATFORM_ADMIN_EMAIL "$email"
            line GOOGLE_CLIENT_ID "$google_id"
            line GOOGLE_CLIENT_SECRET "$GOOGLE_CLIENT_SECRET"
            line GOOGLE_REDIRECT_URI "$url/api/auth/callback"
            line LLM_PROVIDER "$provider"
            if [ "$provider" = workers_ai ]; then
                line EMBEDDING_PROVIDER workers_ai
                line CLOUDFLARE_ACCOUNT_ID "$account"
                line CLOUDFLARE_AI_TOKEN "$CLOUDFLARE_AI_TOKEN"
            else
                line LLM_MODEL "$model"
                line OPENROUTER_API_KEY "$OPENROUTER_API_KEY"
                line EMBEDDING_PROVIDER openai
                line OPENAI_API_KEY "$OPENAI_API_KEY"
            fi
        } >"$ENV_FILE.partial"
    )
    owner_only "$ENV_FILE.partial"
    mv "$ENV_FILE.partial" "$ENV_FILE"
    say "Wrote $ENV_FILE. Keep a copy somewhere safe: backups do not contain it."
}

pg() { compose exec -T postgres "$@"; }
sql() { pg psql -U arc -v ON_ERROR_STOP=1 -q "$@"; }

# Never recreates a running database: a backup comes before any change.
start_database() { up --no-recreate postgres || die "The database did not start."; }

# backup LABEL: writes a checked dump, prints its path and keeps the newest of that label.
backup() {
    local file keep i old=()
    file=$BACKUPS/$1-$(date -u +%Y%m%d-%H%M%S).dump
    mkdir -p "$BACKUPS" && owner_only "$BACKUPS" || return 1
    # Reading the whole dump back also finds a truncated one, which --list alone does not.
    if ! { pg pg_dump -U arc -d arc -Fc </dev/null >"$file.partial" &&
        [ -s "$file.partial" ] &&
        pg pg_restore --list <"$file.partial" | grep "TABLE DATA public tenants " >/dev/null &&
        pg pg_restore -f /dev/null <"$file.partial"; }; then
        rm -f "$file.partial"
        return 1
    fi
    mv "$file.partial" "$file" || return 1
    keep=$(setting "$ENV_FILE" ARC_BACKUP_KEEP)
    # Anything but a positive number would delete the backup just written.
    [[ $keep =~ ^[1-9][0-9]*$ ]] || keep=7
    # The names hold the time, so the glob lists the oldest first.
    old=("$BACKUPS/$1"-*.dump)
    for ((i = 0; i < ${#old[@]} - keep; i++)); do rm -f "${old[i]}"; done
    say "$file"
}

# Loads a dump into a new database and then swaps the names, so a bad file changes nothing.
# The database from before stays as arc_previous.
restore_db() {
    sql -d postgres <<'SQL' &&
-- A backup holds one database, and roles belong to the server.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'arc_app') THEN
        CREATE ROLE arc_app NOLOGIN NOBYPASSRLS;
    END IF;
END $$;
DROP DATABASE IF EXISTS arc_restore WITH (FORCE);
CREATE DATABASE arc_restore;
SQL
        pg pg_restore -U arc -d arc_restore --single-transaction <"$1" &&
        [ "$(sql -d arc_restore -tAc 'SELECT count(*) > 0 FROM schema_migrations' </dev/null)" = t ] &&
        sql -d postgres >/dev/null <<'SQL'
DROP DATABASE IF EXISTS arc_previous WITH (FORCE);
SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'arc';
BEGIN;
ALTER DATABASE arc RENAME TO arc_previous;
ALTER DATABASE arc_restore RENAME TO arc;
COMMIT;
SQL
}

# confirm WORD FLAG "warning"
confirm() {
    say "$3"
    [ "$2" = --yes ] && return
    local typed=''
    read -rp "Type $1 to continue: " typed || true
    [ "$typed" = "$1" ] || die "Nothing changed."
}

cmd_backup() {
    require_setup
    lock
    start_database
    backup arc || die "The backup failed."
}

cmd_restore() {
    local file=${1:-}
    [ -f "$file" ] || die "Usage: deploy/arc.sh restore FILE [--yes]"
    require_setup
    lock
    confirm restore "${2:-}" "This replaces all data with $file."
    start_database
    compose stop web arc
    if ! restore_db "$file"; then
        up || say "ARC did not start again. See: deploy/arc.sh status" >&2
        die "The backup could not be restored. Your data is unchanged."
    fi
    up || die "Restored, but ARC did not start. The data from before is in the database arc_previous."
    say "Restored $file. The data from before is kept in the database arc_previous."
}

# Removes images that no release refers to. A published image that is still in use stays.
remove_images() {
    local image
    for image in "$@"; do
        case $image in
        "" | "$ARC_IMAGE" | "$ARC_WEB_IMAGE" | "${OLD_APP:-}" | "${OLD_WEB:-}") ;;
        *) docker image rm "$image" >/dev/null 2>&1 || true ;;
        esac
    done
}

go_back() {
    say "The new version did not become healthy. Going back to the previous one." >&2
    compose logs --no-color --tail 30 arc web >&2 || true
    local bad_app=$ARC_IMAGE bad_web=$ARC_WEB_IMAGE
    use_images "$OLD_APP" "$OLD_WEB"
    if compose stop web arc && restore_db "$DUMP" && up; then
        remove_images "$bad_app" "$bad_web"
        say "The update failed. The previous version runs again, with the data from before the update." >&2
    else
        say "The update failed, and so did going back. Your data is in $DUMP. See 'When it does not start' in docs/SELF-HOSTING.md." >&2
    fi
}

cmd_update() {
    local version='' new_app new_web stale_app stale_web
    if [ $# -gt 0 ]; then
        [ "$1" = --version ] && [ -n "${2:-}" ] || die "Usage: deploy/arc.sh update [--version X.Y.Z]"
        version=$2
    fi
    require_setup
    lock
    OLD_APP=$ARC_IMAGE OLD_WEB=$ARC_WEB_IMAGE
    stale_app=$(setting "$RELEASE" previous_app)
    stale_web=$(setting "$RELEASE" previous_web)
    make_images "$version" # the old version keeps running while this builds
    new_app=$ARC_IMAGE new_web=$ARC_WEB_IMAGE
    use_images "$OLD_APP" "$OLD_WEB"
    start_database
    compose stop web arc # nothing may write after the backup
    if ! DUMP=$(backup update); then
        up || true
        die "The backup failed, so nothing was updated."
    fi
    use_images "$new_app" "$new_web"
    SWITCHING=1
    up || exit 1 # on_exit goes back
    SWITCHING=''
    write_release "$new_app" "$new_web" "$OLD_APP" "$OLD_WEB" "${DUMP##*/}"
    remove_images "$stale_app" "$stale_web"
    say "Updated to $new_app. To undo: deploy/arc.sh rollback"
}

cmd_rollback() {
    local app web dump
    require_setup
    lock
    app=$(setting "$RELEASE" previous_app)
    web=$(setting "$RELEASE" previous_web)
    dump=$BACKUPS/$(setting "$RELEASE" previous_backup)
    [ -n "$app" ] && [ -f "$dump" ] || die "There is no earlier version to go back to."
    docker image inspect "$app" "$web" >/dev/null 2>&1 || die "The previous images are no longer on this machine."
    confirm rollback "${1:-}" "This returns to the version and data from before the last update ($dump). What was added since then leaves the app; it stays in the database arc_previous."
    start_database
    compose stop web arc
    if ! restore_db "$dump"; then
        up || true
        die "The backup could not be restored. Nothing changed."
    fi
    local left_app=$ARC_IMAGE left_web=$ARC_WEB_IMAGE
    use_images "$app" "$web"
    write_release "$app" "$web"
    up || die "Went back, but ARC did not start. The newer data is in the database arc_previous."
    remove_images "$left_app" "$left_web"
    say "Back on $app."
}

# Names and emails travel as arguments, never inside a shell or SQL string.
company() { compose exec -T arc python -m arc.setup.company "$@" </dev/null; }

cmd_company() {
    case ${1:-} in
    add)
        [ $# -eq 3 ] || die 'Usage: deploy/arc.sh company add "Company name" admin@example.com'
        require_setup
        lock # or an update that goes back would silently undo it
        company add -- "$2" "$3"
        ;;
    remove)
        [ $# -ge 2 ] || die "Usage: deploy/arc.sh company remove ID [--yes]"
        require_setup
        lock
        company show -- "$2" # fails for an unknown id
        confirm "$2" "${3:-}" "This deletes the company and everything listed above."
        local dump
        dump=$(backup remove) || die "The backup failed, so nothing was deleted."
        company remove -- "$2"
        say "The data from before is in $dump"
        ;;
    *) die "Usage: deploy/arc.sh company add|remove ..." ;;
    esac
}

cmd_status() {
    require_setup
    local latest
    # shellcheck disable=SC2012 # our own file names; ls sorts them by time
    latest=$(ls -1t "$BACKUPS"/*.dump 2>/dev/null | head -n 1) || true
    say "Address: $(setting "$ENV_FILE" FRONTEND_URL)"
    say "Version: $ARC_IMAGE"
    say "Latest backup: ${latest:-none}"
    compose ps
}

command=${1:-help}
[ $# -eq 0 ] || shift
case $command in
setup) cmd_setup "$@" ;;
update) cmd_update "$@" ;;
rollback) cmd_rollback "$@" ;;
backup) cmd_backup ;;
restore) cmd_restore "$@" ;;
company) cmd_company "$@" ;;
status) cmd_status ;;
help | --help | -h) usage ;;
*) usage >&2 && exit 2 ;;
esac

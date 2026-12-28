#!/usr/bin/env bash
# Sets up a throwaway ARC with arc.sh and checks what docs/SELF-HOSTING.md promises.
# Uses its own compose project and ports, and removes all it created. Needs Docker and curl.
set -euo pipefail
export MSYS_NO_PATHCONV=1
cd "$(dirname "${BASH_SOURCE[0]}")/.."

export COMPOSE_PROJECT_NAME=${ARC_TEST_PROJECT:-arc-selfhost-test}
PORT=${ARC_TEST_PORT:-18080}
URL=http://localhost:$PORT
WORK=$(mktemp -d)
# Docker on Windows needs a Windows path.
if command -v cygpath >/dev/null; then WORK=$(cygpath -m "$WORK"); fi
export ARC_ENV_FILE=$WORK/home/.env
export ARC_HEALTH_TIMEOUT=150
export GOOGLE_CLIENT_SECRET=test-google-secret-must-not-leak
export CLOUDFLARE_AI_TOKEN=test-cloudflare-token-must-not-leak
mkdir -p "$WORK/home"

pg=$COMPOSE_PROJECT_NAME-postgres-1
arc() { bash deploy/arc.sh "$@"; }
step() { printf '\n== %s\n' "$*"; }
fail() { printf 'FAILED: %s\n' "$*" >&2; exit 1; }
# Runs a command that has to fail, keeping its output in $out.
refused() { if out=$("$@" 2>&1); then fail "should have been refused: $*"; fi; }
sql() { docker exec -i "$pg" psql -U arc -d arc -v ON_ERROR_STOP=1 -qtA "$@"; }
# Rows of every table, except the two that fill up by themselves.
counts() {
    sql -c "SELECT table_name, (xpath('/row/c/text()', query_to_xml(format(
        'SELECT count(*) c FROM public.%I', table_name), false, true, '')))[1]::text
        FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'
        AND table_name NOT IN ('api_request_records', 'jobs') ORDER BY 1"
}
same_data() { [ "$(counts)" = "$before" ] || fail "$1: the row counts differ: $(diff <(echo "$before") <(counts))"; }
# curl writes to a file: in Git Bash its own /dev/null cannot be opened here.
status_of() { curl -s -o "$WORK/body" -w '%{http_code}' "$@"; }
# A copy of the checkout, to release something different from it.
checkout() {
    mkdir -p "$1"
    git ls-files -z --cached --others --exclude-standard -- \
        Dockerfile .dockerignore pyproject.toml src scripts demo frontend deploy | xargs -0 cp --parents -t "$1"
}

cleanup() {
    local code=$?
    if [ "$code" != 0 ]; then docker logs --tail 40 "$COMPOSE_PROJECT_NAME-arc-1" >&2 || true; fi
    ARC_DB_PASSWORD=x docker compose -f deploy/compose.yml down -v --remove-orphans >/dev/null 2>&1 || true
    docker image ls --format '{{.Repository}}:{{.Tag}}' |
        grep -E "^$COMPOSE_PROJECT_NAME(-web)?:" | xargs -r docker image rm >/dev/null 2>&1 || true
    rm -rf "$WORK"
    exit "$code"
}
trap cleanup EXIT

step "fresh setup"
settings=(--domain localhost --admin-email admin@example.test --google-client-id 123.apps.googleusercontent.com
    --provider workers_ai --cloudflare-account-id 0123456789abcdef0123456789abcdef --http-port "$PORT")
out=$(arc setup "${settings[@]}" 2>&1) || fail "setup: $out"
secrets=$(sed -nE "s/^(ARC_DB_PASSWORD|JWT_SECRET|CONNECTOR_ENCRYPTION_KEY|GOOGLE_CLIENT_SECRET|CLOUDFLARE_AI_TOKEN)='(.*)'$/\2/p" "$ARC_ENV_FILE")
[ "$(echo "$secrets" | wc -l)" = 5 ] || fail "expected five secrets in the settings"
no_secrets() { if grep -qF -e "$secrets" <<<"$1"; then fail "a secret appears in $2"; fi; }
no_secrets "$out" "the setup output"
if [ "$(uname -s)" = Linux ]; then
    [ "$(stat -c %a "$ARC_ENV_FILE")" = 600 ] || fail "the settings are readable by others"
fi
written=$(cat "$ARC_ENV_FILE")
refused arc setup "${settings[@]}"
[ "$(cat "$ARC_ENV_FILE")" = "$written" ] || fail "setup changed existing settings"
ARC_ENV_FILE=$WORK/second/.env refused arc setup "${settings[@]}"
grep -q "already in use" <<<"$out" || fail "a taken port was not reported: $out"

step "web app and API on one address"
curl -fsS "$URL/" | grep -F '<div id="root">' >/dev/null || fail "no web app"
curl -fsSI "$URL/app/deep/link" | grep -i '^content-security-policy:' >/dev/null || fail "no security headers"
[ "$(curl -fsS "$URL/api/health")" = '{"status":"ok"}' ] || fail "the API is not reachable through /api"
google=$(curl -s -o "$WORK/body" -w '%{redirect_url}' "$URL/api/auth/google")
[[ $google == *"redirect_uri=http%3A%2F%2Flocalhost%3A$PORT%2Fapi%2Fauth%2Fcallback"* ]] ||
    fail "Google sign-in does not come back to this address: $google"
[ "$(status_of -X POST -H 'Content-Type: application/json' -d '{"user_id":"x"}' "$URL/api/internal/dev/auth/login")" = 404 ] ||
    fail "development sign-in is reachable"
[ "$(status_of "$URL/api/internal/dev/auth/reference-personas")" = 404 ] || fail "demo people are reachable"

step "a forged client address does not escape the rate limit"
for i in $(seq 40); do
    code=$(status_of -H "X-Forwarded-For: 203.0.113.$i" "$URL/api/auth/google")
    [ "$code" != 429 ] || break
done
[ "$code" = 429 ] || fail "forged X-Forwarded-For gets a new rate limit each time"
# Limits are per visitor only if ARC sees the visitor's address and not the proxy's.
proxy=$(docker inspect -f '{{range .NetworkSettings.Networks}}{{.IPAddress}} {{end}}' "$COMPOSE_PROJECT_NAME-web-1")
seen=$(docker logs "$COMPOSE_PROJECT_NAME-arc-1" 2>&1 | sed -n 's/.*rate_limit_rejected category=auth ip=\([^ ]*\).*/\1/p' | tail -n 1)
[[ -n $seen && " $proxy" != *" $seen "* ]] || fail "ARC sees the proxy as the client: '$seen'"

step "nothing exposed or leaked"
[ -z "$(docker port "$pg")" ] || fail "the database is published"
[ -z "$(docker port "$COMPOSE_PROJECT_NAME-arc-1")" ] || fail "the API is published next to the web container"
no_secrets "$(docker logs "$COMPOSE_PROJECT_NAME-arc-1" 2>&1; docker logs "$COMPOSE_PROJECT_NAME-web-1" 2>&1)" "a log"
no_secrets "$(docker inspect "$COMPOSE_PROJECT_NAME-web-1")" "the web container"
for image in $(docker image ls --format '{{.Repository}}:{{.Tag}}' | grep -E "^$COMPOSE_PROJECT_NAME(-web)?:"); do
    no_secrets "$(docker history --no-trunc "$image"; docker image inspect "$image")" "the image $image"
done

step "companies"
name="O'Brien & \"Sons\"; DROP TABLE users; \$(id)"
arc company add "$name" admin@obrien.test
arc company add "Second Co" admin@obrien.test
companies=$(counts)
out=$(arc company add "$name" admin@obrien.test)
grep -q "Nothing changed" <<<"$out" || fail "adding twice: $out"
[ "$(counts)" = "$companies" ] || fail "adding twice changed data"
[ "$(sql -c "SELECT name FROM tenants WHERE id <> 'second-co'")" = "$name" ] || fail "the name was altered"

step "backup, lose data, restore"
sql -c "INSERT INTO knowledge_documents (id, tenant_id, source, provenance, content)
    SELECT 'doc-' || i, 'second-co', 'manual_upload', 'test', 'content ' || i FROM generate_series(1, 200) i"
before=$(counts)
echo "ARC_BACKUP_KEEP='0'" >>"$ARC_ENV_FILE" # nonsense must not delete the new backup
dump=$(arc backup | tail -n 1)
[ -s "$dump" ] || fail "no backup file"
sql -c "DELETE FROM tenants"
arc restore "$dump" --yes
same_data "restore"
head -c 3000 "$dump" >"$WORK/cut.dump"
refused arc restore "$WORK/cut.dump" --yes
same_data "a damaged backup"

step "remove a company"
refused arc company remove second-co <<<"wrong"
same_data "a mistyped id"
arc company remove second-co --yes
[ "$(sql -c "SELECT string_agg(name, ',') FROM tenants")" = "$name" ] || fail "removed the wrong company"
[ "$(sql -c "SELECT count(*) FROM knowledge_documents")" = 0 ] || fail "data was left behind"
arc restore "$dump" --yes
same_data "restore after a removal"

first=$(cat "$WORK/home/release")
# goes_back DIRECTORY WHAT: the update from there must fail and leave version and data alone.
goes_back() {
    refused bash "$1/deploy/arc.sh" update
    grep -q "The previous version runs again" <<<"$out" || fail "$2: $(tail -n 30 <<<"$out")"
    same_data "$2"
    [ "$(cat "$WORK/home/release")" = "$first" ] || fail "$2: the release record changed"
    curl -fsS "$URL/api/health" >/dev/null || fail "$2: ARC does not answer"
}

step "update to an image that does not start"
checkout "$WORK/bad-image"
sed -i '0,/^USER 1000:1000$/s//&\nENTRYPOINT ["false"]/' "$WORK/bad-image/Dockerfile"
goes_back "$WORK/bad-image" "broken image"

step "update with a migration that fails after another destroyed data"
checkout "$WORK/bad-migration"
echo "DELETE FROM knowledge_documents;" >"$WORK/bad-migration/src/arc/db/migrations/9998_destroy.sql"
echo "SELECT 1 / 0;" >"$WORK/bad-migration/src/arc/db/migrations/9999_fail.sql"
goes_back "$WORK/bad-migration" "failing migration"
[ "$(sql -c "SELECT count(*) FROM schema_migrations WHERE name LIKE '999%'")" = 0 ] || fail "the failed release is still recorded"

step "good update, then rollback on request"
checkout "$WORK/next"
echo "CREATE TABLE next_release (id int);" >"$WORK/next/src/arc/db/migrations/9990_next.sql"
bash "$WORK/next/deploy/arc.sh" update
[ "$(sql -c "SELECT to_regclass('next_release')")" = next_release ] || fail "the update did not arrive"
[ "$(cat "$WORK/home/release")" != "$first" ] || fail "the release record did not change"
arc rollback --yes
[ -z "$(sql -c "SELECT to_regclass('next_release')")" ] || fail "rollback kept the new schema"
same_data "rollback"
refused arc rollback --yes

step "restore on an empty server"
ARC_DB_PASSWORD=x docker compose -f deploy/compose.yml down -v >/dev/null 2>&1
arc restore "$dump" --yes
same_data "restore on an empty server"
curl -fsS "$URL/api/health" >/dev/null || fail "ARC does not answer after the restore"

printf '\nAll self-hosting checks passed.\n'

#!/usr/bin/env bash
# Open Persona: build and roll out the checked-out commit on the core host.
#
# Order, each step stopping the deploy on failure:
#   1. preflight (env files complete, no token left)
#   2. refuse an EMPTY database: production is restored from backup first (restore.sh);
#      migrating an empty database would create a fresh schema that the restore then
#      refuses to overwrite
#   3. keep the images the running containers use as :previous (the rollback)
#   4. build natively on the host (it competes with live traffic: deploy off-hours), then
#      prune the build cache
#   5. a pg_dump BEFORE migrating (migrations are not reversible by image rollback)
#   6. migrate: the `migrate` service runs packages/api/release.py once
#   7. up -d, then wait for api /livez and /healthz
#   8. smoke through Caddy
#
# Voice and LiveKit run on the voice host (docker-compose.voice.yml, bin/deploy_voice.sh),
# not here: this script neither builds, starts nor waits for them. It starts pglink, the
# voice host's way to Postgres, only on a host that opted in (/etc/open-persona/voicelink,
# bin/lib/compose.sh voice_link_wanted); that needs the WireGuard tunnel up first
# (bin/voicelink.sh). Without the opt-in this deploy is the core's alone, as before the
# voice host. Compose is reached through bin/lib/compose.sh, which applies the host profile
# (hosts/<profile>.env).
#
# The core migrates BEFORE the voice host deploys: deploy_voice.sh refuses a checkout whose
# schema head the core's database has not reached.
#
# Usage: bin/deploy.sh [--skip-build]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
export OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
export OP_DATA_DIR="${OP_DATA_DIR:-/srv/open-persona}"
export OP_IMAGE_TAG="${OP_IMAGE_TAG:-current}"
SKIP_BUILD=0
[ "${1:-}" = "--skip-build" ] && SKIP_BUILD=1

die() { echo "deploy: FAILED: $*" >&2; exit 1; }
say() { echo "deploy: $*" >&2; }

# shellcheck source=lib/compose.sh
. "${SCRIPT_DIR}/lib/compose.sh"
require_role core
# Every `compose exec` and `compose run` here reads from /dev/null: it reads stdin otherwise,
# and would swallow the rest of a script fed to bash on stdin (`ssh host bash -s < deploy.sh`).
# The database, the images and the data live on the block volume: never deploy without it.
require_data_mount

# --- 1 ------------------------------------------------------------------------------
"${SCRIPT_DIR}/preflight.sh" --env-only || die "preflight"
say "host profile: ${OP_HOST_PROFILE}"
# pglink publishes on the tunnel's address, so `up` fails without the tunnel. Stop here,
# before anything is built or migrated, and say both ways on.
if voice_link_wanted && ! tunnel_carries "${OP_WG_CORE_ADDRESS}"; then
  die "this host runs pglink (${VOICELINK_FLAG}) but ${OP_WG_INTERFACE} does not carry" \
    "${OP_WG_CORE_ADDRESS}: bring the tunnel up (sudo systemctl start wg-quick@${OP_WG_INTERFACE})," \
    "or deploy the core alone for this run with OP_VOICELINK=0 (RUNBOOK.md, 'Phase B: the voice host')"
fi

# --- 2 ------------------------------------------------------------------------------
compose up -d postgres
ready=0
for _ in $(seq 1 60); do
  if compose exec -T postgres pg_isready -h 127.0.0.1 -U persona -d persona </dev/null >/dev/null 2>&1; then
    ready=1; break
  fi
  sleep 2
done
[ "${ready}" = 1 ] || die "postgres did not become ready"
tables="$(compose exec -T postgres psql -U persona -d persona -X -q -t -A \
  -c "SELECT count(*) FROM pg_tables WHERE schemaname = 'public'" </dev/null)" \
  || die "could not query the database"
[ "${tables}" != "0" ] || die "the database is empty: run bin/restore.sh first (RUNBOOK.md step 5)"
# The api's DATABASE_URL is persona_platform: it must exist and must not be a superuser.
platform_super="$(compose exec -T postgres psql -U persona -d persona -X -q -t -A \
  -c "SELECT rolsuper::text FROM pg_roles WHERE rolname = 'persona_platform'" </dev/null)" \
  || die "could not query the database"
[ "${platform_super}" = "false" ] \
  || die "persona_platform is missing or a superuser: run bin/restore.sh --roles-only"

# --- 3 ------------------------------------------------------------------------------
# :previous is the image the RUNNING container uses, not whatever :current points at:
# after a failed migrate, :current is already the new build while the old containers
# still serve. Only a build replaces :current, so --skip-build leaves :previous alone.
if [ "${SKIP_BUILD}" = 0 ]; then
  for svc in api; do
    cid="$(compose ps -q "${svc}" 2>/dev/null || true)"
    [ -n "${cid}" ] || continue
    running="$(docker inspect --format '{{.Image}}' "${cid}")"
    docker image tag "${running}" "open-persona/${svc}:previous"
    say "rollback image for ${svc}: ${running:7:12}"
  done
fi

# --- 4 ------------------------------------------------------------------------------
# The build runs inside dockerd (BuildKit), so `nice` on this client would change
# nothing: a build competes with live calls for CPU. Deploy outside call hours.
if [ "${SKIP_BUILD}" = 0 ]; then
  say "building $(git -C "${KIT_DIR}" rev-parse --short HEAD)"
  compose build
  # The build succeeded (set -e): drop BuildKit's cache, which grows by every build and is
  # not needed to run or roll back (R9-289). A prune that fails never fails the deploy.
  docker builder prune -f >/dev/null || say "WARNING: could not prune the build cache"
fi

# --- 5 ------------------------------------------------------------------------------
umask 077
mkdir -p "${OP_DATA_DIR}/backups"
dump="${OP_DATA_DIR}/backups/pre-deploy-$(date -u +%Y%m%dT%H%M%SZ).dump"
say "pre-migrate dump: ${dump}"
compose exec -T postgres pg_dump -U persona -Fc persona </dev/null > "${dump}" || die "pre-migrate dump"
chmod 600 "${dump}"

# --- 6 ------------------------------------------------------------------------------
say "migrating"
compose run --rm migrate </dev/null \
  || die "migration failed; nothing was restarted (the old containers still serve)"

# --- 7 ------------------------------------------------------------------------------
# Caddy runs with its admin API off, so a bad Caddyfile is only found at start: check it
# first, with the same image and env file.
compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile \
  </dev/null >/dev/null || die "the Caddyfile does not validate (run the same command without >/dev/null)"
# The api's HOME (/var/lib/persona/home in the container) must exist and belong to the data
# uid: the image's own home belongs to uid 1000. Made here rather than by provision.sh,
# because restore.sh refuses to unpack into a data directory that is not empty.
sudo install -d -o "${OP_DATA_UID}" -g "${OP_DATA_UID}" -m 0700 "${OP_DATA_DIR}/persona/home"
say "starting"
compose up -d --remove-orphans

wait_for() {
  local what="$1" seconds="$2"; shift 2
  for _ in $(seq 1 $((seconds / 5))); do
    if "$@" >/dev/null 2>&1; then say "${what}: ok"; return 0; fi
    sleep 5
  done
  return 1
}
wait_for "api /livez" 900 curl -fsS --max-time 4 http://127.0.0.1:8000/livez || die "api /livez"
wait_for "api /healthz (database)" 120 curl -fsS --max-time 4 http://127.0.0.1:8000/healthz || die "api /healthz"

# --- 8 ------------------------------------------------------------------------------
insecure=""
grep -q 'acme-staging' "${OP_ENV_DIR}/caddy.env" && insecure="-k"
if wait_for "caddy -> api" 120 curl -fsS ${insecure} --max-time 6 \
    --resolve "${OP_API_HOST}:443:127.0.0.1" "https://${OP_API_HOST}/livez"; then
  :
else
  say "WARNING: Caddy did not serve ${OP_API_HOST} yet (DNS or the certificate). The services are up."
fi

say "deployed $(git -C "${KIT_DIR}" rev-parse --short HEAD). Rollback: RUNBOOK.md, section 'Rolling back'."

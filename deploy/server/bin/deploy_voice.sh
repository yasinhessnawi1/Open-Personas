#!/usr/bin/env bash
# Open Persona: build and roll out the checked-out commit on the VOICE host (Azure, task T13).
#
# Order, each step stopping the deploy on failure:
#   1. preflight_voice --env-only (env files complete and private, the DSN is persona_voice
#      through the tunnel, the LiveKit key pair agrees)
#   2. the voice link: the tunnel carries this host's address and pglink answers
#   3. keep the images the running voice and livekit containers use as :previous (the
#      rollback), each only when that service answers: after a failed deploy :previous stays
#      the last good image
#   4. refuse to build without OP_DEPLOY_MIN_FREE_GB (default 15) free where Docker keeps its
#      images and on OP_DATA_DIR, after one safe prune (R9-382, as bin/deploy.sh); then build
#      natively on the host. A build competes with live calls for CPU: deploy outside call
#      hours, and a deploy drops the calls in progress
#   5. the core host's schema is this checkout's: the core migrates BEFORE voice deploys
#      (RUNBOOK.md, rulings), so a newer voice never reads a column that is not there yet
#   6. validate Caddyfile.voice, up -d
#   7. wait for voice (any HTTP answer on 127.0.0.1:8001, after its model warm-up) and
#      livekit (200 on 127.0.0.1:7880)
#   8. smoke through Caddy: https://<voice host>/v1/voices answers 401, https://<livekit
#      host>/ answers 200
#   9. only now that the new containers serve: remove the old images and the build cache
#
# Nothing here touches the core host: its database is migrated by its own bin/deploy.sh.
# Compose is reached through bin/lib/compose.sh with the host profile (hosts/azure.env),
# which picks docker-compose.voice.yml and the selfhosted-livekit profile.
#
# Usage: bin/deploy_voice.sh [--skip-build]

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
export OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
export OP_DATA_DIR="${OP_DATA_DIR:-/srv/open-persona}"
export OP_IMAGE_TAG="${OP_IMAGE_TAG:-current}"
SKIP_BUILD=0
[ "${1:-}" = "--skip-build" ] && SKIP_BUILD=1

die() { echo "deploy_voice: FAILED: $*" >&2; exit 1; }
say() { echo "deploy_voice: $*" >&2; }

# shellcheck source=lib/compose.sh
. "${SCRIPT_DIR}/lib/compose.sh"
# shellcheck source=lib/voicelink.sh
. "${SCRIPT_DIR}/lib/voicelink.sh"
# shellcheck source=lib/disk.sh
. "${SCRIPT_DIR}/lib/disk.sh"
# What docker-compose.voice.yml builds, and its project name: all the prune may remove here.
# shellcheck disable=SC2034 # read by lib/disk.sh
DISK_KIT_REPOSITORIES="open-persona/voice open-persona/livekit"
# shellcheck disable=SC2034 # read by lib/disk.sh
DISK_KIT_PROJECT="open-persona-voice"
require_role voice
# Every `compose exec` and `compose run` here reads from /dev/null: it reads stdin otherwise,
# and would swallow the rest of a script fed to bash on stdin.

# --- 1 ------------------------------------------------------------------------------
"${SCRIPT_DIR}/preflight_voice.sh" --env-only || die "preflight_voice"
say "host profile: ${OP_HOST_PROFILE}"

# --- 2 ------------------------------------------------------------------------------
tunnel_carries "${OP_WG_VOICE_ADDRESS}" \
  || die "${OP_WG_INTERFACE} does not carry ${OP_WG_VOICE_ADDRESS}: sudo bin/voicelink.sh up (RUNBOOK.md, 'Phase B: the voice host')"
timeout 5 bash -c ": > /dev/tcp/${OP_WG_CORE_ADDRESS}/${OP_PGLINK_PORT}" 2>/dev/null \
  || die "pglink does not answer at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT} (the core host's tunnel and pglink: bin/voicelink.sh check on both hosts)"
say "voice link: pglink answers through the tunnel"

# --- 3 ------------------------------------------------------------------------------
# :previous is the image the RUNNING container uses (see bin/deploy.sh for why). Only a
# build replaces :current, so --skip-build leaves :previous alone. And only a service that
# answers is worth rolling back to: after a failed swap the running image is the broken
# build, and tagging it would untag the last good one, which the prune then removes for good
# (R9-382, as R9-379 on the core).
# Voice has no unauthenticated route: any HTTP status (a 401) proves the listener.
voice_answers() {
  local code
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 4 http://127.0.0.1:8001/v1/voices || true)"
  [ -n "${code}" ] && [ "${code}" != 000 ]
}
livekit_answers() { curl -fsS --max-time 4 http://127.0.0.1:7880/ >/dev/null 2>&1; }
if [ "${SKIP_BUILD}" = 0 ]; then
  for svc in voice livekit; do
    cid="$(compose ps -q "${svc}" 2>/dev/null || true)"
    [ -n "${cid}" ] || continue
    running="$(docker inspect --format '{{.Image}}' "${cid}")"
    if ! "${svc}_answers"; then
      say "WARNING: the running ${svc} (${running:7:12}) does not answer:" \
        "keeping the existing open-persona/${svc}:previous as the rollback." \
        "After a failed deploy, roll back first (RUNBOOK.md, 'Rolling back voice')."
      continue
    fi
    docker image tag "${running}" "open-persona/${svc}:previous"
    say "rollback image for ${svc}: ${running:7:12}"
  done
fi

# --- 4 ------------------------------------------------------------------------------
# Free space first (lib/disk.sh require_build_space): this host has one disk for everything.
# The build cache goes in step 9, with the old images, once the new containers serve.
if [ "${SKIP_BUILD}" = 0 ]; then
  require_build_space
  say "building $(git -C "${KIT_DIR}" rev-parse --short HEAD)"
  compose build
fi

# --- 5 ------------------------------------------------------------------------------
# The schema revision is read through the tunnel as persona_voice (persona_app's grants
# cover alembic_version), from a throwaway container of the image about to run.
want="$(alembic_head "${KIT_DIR}/../../packages/api/alembic/versions")" \
  || die "could not find this checkout's single alembic head"
have="$(compose run --rm --no-deps -T voice python -c '
import os, psycopg
url = os.environ["PERSONA_VOICE_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
try:
    with psycopg.connect(url, connect_timeout=5) as conn:
        print(conn.execute("SELECT version_num FROM alembic_version").fetchone()[0])
except Exception as exc:
    raise SystemExit(f"cannot read the schema revision: {type(exc).__name__}")
' </dev/null)" || die "could not read the core database's schema revision as persona_voice"
[ "${have}" = "${want}" ] \
  || die "the core database is at ${have}, this checkout expects ${want}: deploy the core host first (or check out the commit it runs)"
say "schema: the core database is at ${have}, as this checkout expects"

# --- 6 ------------------------------------------------------------------------------
compose run --rm --no-deps -T caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile \
  </dev/null >/dev/null || die "Caddyfile.voice does not validate (run the same command without >/dev/null)"
sudo install -d -o "${OP_DATA_UID}" -g "${OP_DATA_UID}" -m 0750 "${OP_DATA_DIR}/voice"
say "starting (calls in progress end here)"
compose up -d --remove-orphans

wait_for() {
  local what="$1" seconds="$2"; shift 2
  for _ in $(seq 1 $((seconds / 5))); do
    if "$@" >/dev/null 2>&1; then say "${what}: ok"; return 0; fi
    sleep 5
  done
  return 1
}
# Voice's boot blocks until the embedder is warm, minutes on a cold model cache.
wait_for "voice on 127.0.0.1:8001" 600 voice_answers || die "voice did not answer (bin/compose.sh logs voice)"
# LiveKit runs here unless the profiles leave it out (the LiveKit Cloud fallback).
case ",${OP_COMPOSE_PROFILES:-}," in
  *,selfhosted-livekit,*)
    wait_for "livekit on 127.0.0.1:7880" 120 livekit_answers \
      || die "livekit did not answer (bin/compose.sh logs livekit)"
    ;;
  *) say "livekit: not run here (LiveKit Cloud)" ;;
esac

# --- 8 ------------------------------------------------------------------------------
insecure=""
grep -q 'acme-staging' "${OP_ENV_DIR}/caddy.env" && insecure="-k"
caddy_says() {  # caddy_says <host> <path> <status>
  local code
  code="$(curl -s ${insecure} -o /dev/null -w '%{http_code}' --max-time 6 \
    --resolve "$1:443:127.0.0.1" "https://$1$2" || true)"
  [ "${code}" = "$3" ]
}
if wait_for "caddy -> voice (401)" 120 caddy_says "${OP_VOICE_HOST}" /v1/voices 401 \
    && wait_for "caddy -> livekit (200)" 60 caddy_says "${OP_LIVEKIT_HOST}" / 200; then
  :
else
  say "WARNING: Caddy did not serve ${OP_VOICE_HOST} and ${OP_LIVEKIT_HOST} yet (DNS or the certificate). The services are up."
fi

# --- 9 ------------------------------------------------------------------------------
# The swap succeeded (voice and livekit answered; every failure above died first), so what is
# old can go (R9-382): the image each build leaves untagged, old tags, and the build cache.
# Kept: :current, :previous, every image a container uses and every other repository's; never
# a volume. A prune that fails warns and never fails the deploy.
prune_old_images
prune_build_cache

say "deployed $(git -C "${KIT_DIR}" rev-parse --short HEAD). Rollback: RUNBOOK.md, 'Phase B: the voice host', 'Rolling back voice'."

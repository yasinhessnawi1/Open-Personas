# shellcheck shell=bash
# Open Persona: the ONE way the kit's scripts reach docker compose. Sourced, never run.
#
# It loads the host profile (lib/profile.sh: $OP_HOST_PROFILE, else
# /etc/open-persona/host-profile, else oracle; the name must match ^[a-z0-9-]+$) and
# hands the same file to compose with `--env-file`, so a restore, a backup, a preflight
# and a deploy all start a service with the same limits and Postgres settings.
#
# The profile's role picks the compose file: `core` (the default) docker-compose.yml, `voice`
# docker-compose.voice.yml. Its OP_COMPOSE_PROFILES (comma separated) become `--profile`
# flags (`selfhosted-livekit` on the voice host). The core's `voicelink` profile (pglink) is
# never in the tracked profile: it is on only where the host itself says so (see
# voice_link_wanted), so a git pull can never turn it on.
#
# The caller sets KIT_DIR (the deploy/server directory) before sourcing this file.

: "${KIT_DIR:?lib/compose.sh needs KIT_DIR}"
# shellcheck source=profile.sh
. "${KIT_DIR}/bin/lib/profile.sh"

# compose_file: the compose file of this host's role, relative to KIT_DIR.
compose_file() {
  case "${OP_HOST_ROLE:-core}" in
    core) echo docker-compose.yml ;;
    voice) echo docker-compose.voice.yml ;;
    *)
      echo "compose: hosts/${OP_HOST_PROFILE}.env: unknown OP_HOST_ROLE '${OP_HOST_ROLE}'" >&2
      return 1
      ;;
  esac
}

compose() {
  local file profile profiles="${OP_COMPOSE_PROFILES:-}" flags=()
  file="$(compose_file)" || return 1
  for profile in ${profiles//,/ }; do
    flags+=(--profile "${profile}")
  done
  if voice_link_wanted; then
    flags+=(--profile voicelink)
  fi
  docker compose --env-file "${KIT_DIR}/hosts/${OP_HOST_PROFILE}.env" \
    -f "${KIT_DIR}/${file}" ${flags[@]+"${flags[@]}"} "$@"
}

# require_role <role>: stops the calling script on a host of another role.
require_role() {
  if [ "${OP_HOST_ROLE:-core}" != "$1" ]; then
    echo "$(basename "$0"): this is a ${OP_HOST_ROLE:-core} host (profile ${OP_HOST_PROFILE});" \
      "this script is for a $1 host" >&2
    exit 1
  fi
}

# voice_link_wanted: this core host runs pglink (the compose profile `voicelink`) and so
# needs the tunnel. Opt-in per host, never in the tracked profile: the host-local file
# VOICELINK_FLAG holds the one word `enabled` (RUNBOOK.md, "Phase B: the voice host", O3).
# Without the file, the core deploys, preflights and checks exactly as before the voice
# host existed. OP_VOICELINK=0 (or 1) overrides the file for one run.
VOICELINK_FLAG=/etc/open-persona/voicelink
voice_link_wanted() {
  [ "${OP_HOST_ROLE:-core}" = core ] || return 1
  case "${OP_VOICELINK:-}" in
    1) return 0 ;;
    0) return 1 ;;
    '') ;;
    *) echo "compose: OP_VOICELINK must be 0 or 1" >&2; exit 1 ;;
  esac
  [ -e "${VOICELINK_FLAG}" ] || return 1
  if [ "$(tr -d '[:space:]' < "${VOICELINK_FLAG}")" = enabled ]; then
    return 0
  fi
  echo "compose: ${VOICELINK_FLAG} must hold the one word 'enabled' (or be removed)" >&2
  exit 1
}

# tunnel_carries <address>: the WireGuard interface is up and holds <address>.
tunnel_carries() {
  ip -4 -o addr show dev "${OP_WG_INTERFACE:-opvoice}" 2>/dev/null | grep -q " $1/"
}

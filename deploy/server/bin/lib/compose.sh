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
# flags: `voicelink` (pglink) on the core host, `selfhosted-livekit` on the voice host.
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
  local file profile flags=()
  file="$(compose_file)" || return 1
  for profile in ${OP_COMPOSE_PROFILES//,/ }; do
    flags+=(--profile "${profile}")
  done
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

# voice_link_wanted: the profile runs pglink (the compose profile `voicelink`).
voice_link_wanted() {
  case ",${OP_COMPOSE_PROFILES:-}," in *,voicelink,*) return 0 ;; esac
  return 1
}

# tunnel_carries <address>: the WireGuard interface is up and holds <address>.
tunnel_carries() {
  ip -4 -o addr show dev "${OP_WG_INTERFACE:-opvoice}" 2>/dev/null | grep -q " $1/"
}

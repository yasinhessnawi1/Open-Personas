#!/usr/bin/env bash
# Open Persona: fill the values that are generated ON THE BOX into the rendered env files.
#
# render_env.py (owner's PC) leaves `__GEN_<NAME>__` tokens for everything that must be
# new on this box: the two database passwords and the LiveKit key pair, plus the box's
# public IPv4 for LiveKit's ICE candidate. This script generates each value ONCE, keeps it
# in ${OP_ENV_DIR}/.generated (mode 0600), and substitutes it in every env file. Running it
# again is safe: a value already generated is reused, never replaced, so the database
# password in postgres.env and in the DSNs of api.env and voice.env always agree.
#
# One value crosses hosts: VOICE_DB_PASSWORD, persona_voice's password. It is generated on
# the CORE host (the one with postgres.env) and copied once into the VOICE host's .generated
# (RUNBOOK.md, "Phase B: the voice host"); here, on a host without postgres.env, it is refused rather
# than generated, because a second value would never match the role's.
#
# It prints names only, never values.
#
# Usage: bin/fill_generated.sh            (OP_ENV_DIR defaults to /opt/open-persona/env)

set -euo pipefail
umask 077

OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
STORE="${OP_ENV_DIR}/.generated"

die() { echo "fill_generated: FAILED: $*" >&2; exit 1; }
[ -d "${OP_ENV_DIR}" ] || die "no ${OP_ENV_DIR}"
touch "${STORE}"
chmod 600 "${STORE}"

hex() { openssl rand -hex "$1"; }

public_ipv4() {
  # Only the voice host's LiveKit needs it (NODE_IP). First the address provision.sh
  # --public-ipv4 recorded (on Azure, as on OCI, the public address is NAT'd 1:1 and never
  # on the interface). Else the source address the kernel uses for the internet, which is
  # the public one only where it sits on the interface itself; a private one is refused
  # below: set NODE_IP by hand.
  local ip
  ip="$(tr -d '[:space:]' < /etc/open-persona/public-ipv4 2>/dev/null || true)"
  [ -n "${ip}" ]     || ip="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}')"
  printf '%s' "${ip}" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$' || return 1
  case "${ip}" in
    10.*|192.168.*|172.1[6-9].*|172.2[0-9].*|172.3[0-1].*) return 1 ;;
  esac
  printf '%s' "${ip}"
}

generate() {
  case "$1" in
    POSTGRES_PASSWORD|APP_DB_PASSWORD|PLATFORM_DB_PASSWORD) hex 32 ;;
    VOICE_DB_PASSWORD)
      [ -f "${OP_ENV_DIR}/postgres.env" ]         || die "VOICE_DB_PASSWORD is the core host's: copy its line from the core's .generated into ${STORE} (RUNBOOK.md, 'Phase B: the voice host'), then run this again"
      hex 32
      ;;
    LIVEKIT_API_KEY) printf 'API%s' "$(hex 8)" ;;
    LIVEKIT_API_SECRET) hex 32 ;;
    NODE_IP) public_ipv4 || die "could not determine the public IPv4; set it by hand in ${STORE} as NODE_IP=<ip>" ;;
    *) die "unknown generated value $1" ;;
  esac
}

stored() { sed -n "s/^$1=//p" "${STORE}" | head -n1; }

tokens="$(cat "${OP_ENV_DIR}"/*.env 2>/dev/null | grep -oE '__GEN_[A-Z0-9_]+__' | sort -u || true)"
if [ -z "${tokens}" ]; then
  echo "fill_generated: nothing to fill"
  exit 0
fi

for token in ${tokens}; do
  name="${token#__GEN_}"; name="${name%__}"
  value="$(stored "${name}")"
  if [ -z "${value}" ]; then
    value="$(generate "${name}")"
    printf '%s=%s\n' "${name}" "${value}" >> "${STORE}"
    echo "fill_generated: generated ${name}"
  else
    echo "fill_generated: reused ${name}"
  fi
  # Generated values are hex, `API`+hex, or a dotted IPv4: none needs sed escaping.
  for f in "${OP_ENV_DIR}"/*.env; do
    if grep -q "${token}" "$f"; then
      sed -i "s|${token}|${value}|g" "$f"
      echo "fill_generated:   into $(basename "$f")"
    fi
  done
done
chmod 600 "${OP_ENV_DIR}"/*.env
echo "fill_generated: done. ${STORE} now holds the generated values: back it up with the env files."

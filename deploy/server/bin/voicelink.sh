#!/usr/bin/env bash
# Open Persona: the voice link, a WireGuard tunnel from the voice host (Azure) to the core
# host (Oracle), over which voice reaches Postgres through pglink (ruling D6, task T13).
# The same script on both hosts; the host profile's role says which end this is.
#
#   sudo bin/voicelink.sh keygen
#       Installs wireguard-tools, makes this host's key pair ONCE (/etc/wireguard/<if>.key,
#       mode 0600, root only) and prints the PUBLIC key, the one thing the other host needs.
#       The private key never leaves this host and is never printed.
#   sudo bin/voicelink.sh up --peer-public-key <key> [--peer-ipv4 <address>]
#       Renders wireguard/opvoice-<role>.conf.template into /etc/wireguard/<if>.conf, starts
#       the tunnel now and at every boot (wg-quick@<if>), and orders docker.service after it,
#       so pglink (core) can bind the tunnel address and voice (voice) finds its database
#       after a reboot or a Spot eviction. --peer-ipv4 is the OTHER host's public IPv4:
#         core:  the voice VM's, the only source ufw admits on the WireGuard port;
#         voice: the Oracle host's, where the tunnel dials.
#       Idempotent: run it again after a key or address change.
#   bin/voicelink.sh check
#       core:  the tunnel, the last handshake, pglink listening on the tunnel address only,
#              and persona_voice's attributes.
#       voice: the tunnel, the last handshake, pglink reachable, then from inside the voice
#              container the role it logs in as (acceptance A6b) and the round trip of 20
#              `SELECT 1` (A6). Needs the voice container running.
#
# Prints public keys, addresses, names and states, never a private key or a password.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
export OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
export OP_DATA_DIR="${OP_DATA_DIR:-/srv/open-persona}"
export OP_IMAGE_TAG="${OP_IMAGE_TAG:-current}"

die() { echo "voicelink: FAILED: $*" >&2; exit 1; }
say() { echo "voicelink: $*" >&2; }

# shellcheck source=lib/compose.sh
. "${SCRIPT_DIR}/lib/compose.sh"
# shellcheck source=lib/voicelink.sh
. "${SCRIPT_DIR}/lib/voicelink.sh"

ROLE="${OP_HOST_ROLE:-core}"
case "${ROLE}" in core | voice) ;; *) die "unknown role ${ROLE}" ;; esac
IF="${OP_WG_INTERFACE:?the host profile sets no OP_WG_INTERFACE}"
: "${OP_WG_PORT:?the host profile sets no OP_WG_PORT}"
: "${OP_WG_CORE_ADDRESS:?the host profile sets no OP_WG_CORE_ADDRESS}"
: "${OP_WG_VOICE_ADDRESS:?the host profile sets no OP_WG_VOICE_ADDRESS}"
: "${OP_PGLINK_PORT:?the host profile sets no OP_PGLINK_PORT}"
# Always /etc/wireguard on a host (the config's PostUp reads the key from there); the tests
# point OP_WG_DIR at a temporary directory to run keygen without root.
WG_DIR="${OP_WG_DIR:-/etc/wireguard}"
KEY="${WG_DIR}/${IF}.key"
CONF="${WG_DIR}/${IF}.conf"
PEER_RECORD="/etc/open-persona/voicelink-peer-ipv4"
DOCKER_DROPIN="/etc/systemd/system/docker.service.d/20-open-persona-voicelink.conf"
if [ "${ROLE}" = core ]; then
  MY_ADDRESS="${OP_WG_CORE_ADDRESS}"
else
  MY_ADDRESS="${OP_WG_VOICE_ADDRESS}"
fi

need_root() { [ "$(id -u)" = 0 ] || die "run as root (sudo)"; }

keygen() {
  need_root
  if ! command -v wg >/dev/null 2>&1; then
    say "installing wireguard-tools"
    DEBIAN_FRONTEND=noninteractive apt-get install -y -q wireguard-tools >/dev/null
  fi
  install -d -m 0700 "${WG_DIR}"
  if [ -s "${KEY}" ]; then
    say "${KEY} exists; kept (delete it by hand only to rotate, then run up again on both hosts)"
  else
    (umask 077 && wg genkey > "${KEY}.tmp" && mv -f "${KEY}.tmp" "${KEY}")
    say "made ${KEY} (mode 0600)"
  fi
  chmod 0600 "${KEY}"
  say "this host's PUBLIC key (give it to the other host's \`up --peer-public-key\`):"
  wg pubkey < "${KEY}"
}

up() {
  need_root
  local peer_key="" peer_ip="" old_ip conf
  while [ $# -gt 0 ]; do
    case "$1" in
      --peer-public-key) peer_key="$2"; shift 2 ;;
      --peer-ipv4) peer_ip="$2"; shift 2 ;;
      *) die "unknown argument: $1" ;;
    esac
  done
  [ -s "${KEY}" ] || die "no ${KEY}: run \`sudo bin/voicelink.sh keygen\` first"
  valid_wg_public_key "${peer_key}" || die "--peer-public-key is not a WireGuard public key"
  valid_public_ipv4 "${peer_ip}" || die "--peer-ipv4 '${peer_ip}' is not a public IPv4 (the OTHER host's)"
  [ "${peer_key}" != "$(wg pubkey < "${KEY}")" ] || die "--peer-public-key is this host's own key"

  conf="$(render_wg_conf "${KIT_DIR}/wireguard/opvoice-${ROLE}.conf.template" "${peer_key}" "${peer_ip}")" \
    || die "could not render the tunnel's config"
  (umask 077 && printf '%s\n' "${conf}" > "${CONF}.tmp" && mv -f "${CONF}.tmp" "${CONF}")
  chmod 0600 "${CONF}"
  say "wrote ${CONF}"

  if [ "${ROLE}" = core ]; then
    # The WireGuard port, from the voice VM's address only. A rule for an earlier address
    # goes, so a re-run after the VM's address changed leaves one rule.
    old_ip="$(tr -d '[:space:]' < "${PEER_RECORD}" 2>/dev/null || true)"
    if [ -n "${old_ip}" ] && [ "${old_ip}" != "${peer_ip}" ]; then
      ufw delete allow from "${old_ip}" to any port "${OP_WG_PORT}" proto udp >/dev/null 2>&1 || true
    fi
    ufw allow from "${peer_ip}" to any port "${OP_WG_PORT}" proto udp comment 'wireguard: the voice host'
  fi
  install -d -m 0755 /etc/open-persona
  printf '%s\n' "${peer_ip}" > "${PEER_RECORD}"
  chmod 0644 "${PEER_RECORD}"

  # Docker waits for the tunnel at boot (and after a Spot eviction): pglink publishes on the
  # tunnel address, which must exist before Docker starts it. Wants, not Requires: a tunnel
  # that fails must never keep the rest of the host's containers down.
  install -d -m 0755 "$(dirname "${DOCKER_DROPIN}")"
  printf '[Unit]\nWants=wg-quick@%s.service\nAfter=wg-quick@%s.service\n' "${IF}" "${IF}" \
    > "${DOCKER_DROPIN}"
  chmod 0644 "${DOCKER_DROPIN}"
  # The container firewall (bin/container_firewall.sh, run by the metadata-block unit at
  # every Docker start): on the core, traffic arriving on the tunnel reaches pglink's port
  # and no other container port. Reinstalled here so a host provisioned before it gets it.
  install -m 0644 "${KIT_DIR}/systemd/open-persona-metadata-block.service" /etc/systemd/system/
  systemctl daemon-reload
  systemctl enable "wg-quick@${IF}.service" >/dev/null
  systemctl restart "wg-quick@${IF}.service"
  systemctl restart open-persona-metadata-block.service \
    || say "WARNING: open-persona-metadata-block.service did not restart (is Docker running?)"
  tunnel_carries "${MY_ADDRESS}" || die "${IF} came up without ${MY_ADDRESS}"
  say "${IF} up with ${MY_ADDRESS}; it starts at every boot, before Docker"
  wg show "${IF}"
  if [ "${ROLE}" = core ]; then
    voice_link_wanted \
      || say "next: opt this host in, echo enabled | sudo tee ${VOICELINK_FLAG} (RUNBOOK.md, O3)"
    say "then: bin/deploy.sh (it starts pglink), then bin/voicelink.sh check"
  else
    say "next: bin/voicelink.sh check once the core's pglink runs, then bin/deploy_voice.sh"
  fi
}

handshake_age() {  # seconds since the last handshake, or nothing
  local last
  last="$(sudo wg show "${IF}" latest-handshakes 2>/dev/null | awk 'NR==1 {print $2}')"
  [ -n "${last}" ] && [ "${last}" != 0 ] && echo $(( $(date +%s) - last ))
}

# The probe the voice container runs: who it logs in as and the round trip, never the DSN.
VOICE_PROBE='
import os, statistics, time
import psycopg
url = os.environ["PERSONA_VOICE_DATABASE_URL"].replace("postgresql+psycopg://", "postgresql://", 1)
try:
    with psycopg.connect(url, connect_timeout=5) as conn:
        user, sup, byp = conn.execute(
            "SELECT current_user, rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ).fetchone()
        member = conn.execute("SELECT pg_has_role(current_user, %s, %s)", ("persona_app", "MEMBER")).fetchone()[0]
        times = []
        for _ in range(20):
            t0 = time.perf_counter()
            conn.execute("SELECT 1").fetchone()
            times.append((time.perf_counter() - t0) * 1000)
except Exception as exc:
    raise SystemExit(f"cannot reach the database: {type(exc).__name__}")
print(f"role {user}: rolsuper={sup} rolbypassrls={byp} member_of_persona_app={member}")
print(f"20 x SELECT 1: median {statistics.median(times):.2f} ms, max {max(times):.2f} ms")
ok = user == "persona_voice" and not sup and not byp and member
raise SystemExit(0 if ok else 1)
'

check() {
  local fails=0 age listeners
  if tunnel_carries "${MY_ADDRESS}"; then say "ok    ${IF} up with ${MY_ADDRESS}"
  else say "FAIL  ${IF} is down or lacks ${MY_ADDRESS}"; fails=$((fails + 1)); fi
  age="$(handshake_age || true)"
  if [ -n "${age}" ] && [ "${age}" -lt 180 ]; then say "ok    last handshake ${age} s ago"
  else say "FAIL  no handshake in the last 3 minutes (${age:-never})"; fails=$((fails + 1)); fi

  if [ "${ROLE}" = core ] && ! voice_link_wanted; then
    say "FAIL  this host has not opted in to the voice link (${VOICELINK_FLAG}): pglink does not run"
    fails=$((fails + 1))
  fi
  if [ "${ROLE}" = core ]; then
    listeners="$(ss -H -ltn "sport = :${OP_PGLINK_PORT}" | awk '{print $4}' | sort -u)"
    if [ "${listeners}" = "${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}" ]; then
      say "ok    pglink listens on ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT} only"
    else
      say "FAIL  pglink listeners: '$(echo ${listeners})', want ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT} only"
      fails=$((fails + 1))
    fi
    local attrs
    attrs="$(compose exec -T postgres psql -U persona -d persona -X -q -t -A -F '|' -c \
      "SELECT rolsuper, rolbypassrls, pg_has_role('persona_voice', 'persona_app', 'MEMBER') FROM pg_roles WHERE rolname = 'persona_voice'" \
      </dev/null 2>/dev/null || true)"
    if [ "${attrs}" = "f|f|t" ]; then say "ok    persona_voice: no superuser, RLS enforced, member of persona_app"
    else say "FAIL  persona_voice is missing or wrong (bin/restore.sh --roles-only)"; fails=$((fails + 1)); fi
  else
    if timeout 5 bash -c ": > /dev/tcp/${OP_WG_CORE_ADDRESS}/${OP_PGLINK_PORT}" 2>/dev/null; then
      say "ok    pglink answers at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}"
    else
      say "FAIL  pglink does not answer at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}"; fails=$((fails + 1))
    fi
    if compose exec -T voice python -c "${VOICE_PROBE}" </dev/null; then
      say "ok    voice logs in as persona_voice, RLS enforced (A6b); record the median (A6)"
    else
      say "FAIL  the probe from the voice container failed (is voice running?)"; fails=$((fails + 1))
    fi
  fi
  [ "${fails}" = 0 ] && { say "all checks passed"; return 0; }
  say "${fails} check(s) failed"
  return 1
}

cmd="${1:-}"
[ $# -gt 0 ] && shift
case "${cmd}" in
  keygen) keygen ;;
  up) up "$@" ;;
  check) check ;;
  *) sed -n '2,24p' "$0"; exit 2 ;;
esac

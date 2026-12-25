#!/usr/bin/env bash
# Open Persona: checks before (and after) bringing voice up on the VOICE host (Azure, T13).
#
#   bin/preflight_voice.sh --env-only   env files present, private, complete; voice logs in
#                                       as persona_voice through the tunnel; the LiveKit key
#                                       pair agrees (bin/deploy_voice.sh runs this)
#   bin/preflight_voice.sh              also: the host as provision.sh left it, the voice
#                                       link, alerts, firewall and listener allowlists,
#                                       published ports, the metadata block, DNS
#
# Prints names and states only, never a value. Exit 1 on any failed check.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
OP_ALERT_DIR="${OP_ALERT_DIR:-/var/lib/open-persona/alerts}"
ENV_ONLY=0
# shellcheck source=lib/compose.sh
. "${SCRIPT_DIR}/lib/compose.sh"
require_role voice
[ "${1:-}" = "--env-only" ] && ENV_ONLY=1

fails=0
ok()   { echo "preflight_voice: ok    $*"; }
bad()  { echo "preflight_voice: FAIL  $*" >&2; fails=$((fails + 1)); }
warn() { echo "preflight_voice: warn  $*" >&2; }
has()  { grep -q "$2" <<<"$1"; }
hasE() { grep -qE "$2" <<<"$1"; }
# The value of NAME in an env file, its single quotes (render_env.py) dropped. Compared
# here, never printed.
env_value() { sed -n "s/^$2='\{0,1\}\(.*\)'\{0,1\}\$/\1/p" "${OP_ENV_DIR}/$1" 2>/dev/null | sed "s/'\$//" | head -n1; }

# --- env files ------------------------------------------------------------------------
# The voice host reads no api, postgres, migrate or offsite file: those stay on the core.
required="common voice livekit caddy alert"
for f in ${required}; do
  path="${OP_ENV_DIR}/${f}.env"
  if [ ! -f "${path}" ]; then bad "${f}.env missing"; continue; fi
  mode="$(stat -c '%a' "${path}")"
  [ "${mode}" = "600" ] || bad "${f}.env mode is ${mode}, want 600"
  left="$(grep -oE '^[A-Z][A-Z0-9_]*=.*__(OWNER|OWNER_CLERK_PROD|GITHUB_PRODUCTION|MISSING_FROM_DOTENV|LIVEKIT_[A-Z_]+|GEN_[A-Z0-9_]+|FROM_ENV[A-Z0-9_:]*)__' "${path}" | cut -d= -f1)"
  if [ -n "${left}" ]; then
    bad "${f}.env still has unresolved values: $(echo ${left})"
  else
    ok "${f}.env complete"
  fi
done
for f in api postgres migrate; do
  [ ! -e "${OP_ENV_DIR}/${f}.env" ] || bad "${f}.env is here: it belongs to the core host; remove it"
done

# The database: persona_voice, at pglink on the core's tunnel address, and no other role.
dsn="$(env_value voice.env PERSONA_VOICE_DATABASE_URL)"
want_prefix="postgresql+psycopg://persona_voice:"
want_at="@${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}/persona"
case "${dsn}" in
  "${want_prefix}"*"${want_at}" | "${want_prefix}"*"${want_at}?"*)
    ok "voice logs in as persona_voice at pglink (${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT})" ;;
  *) bad "voice.env PERSONA_VOICE_DATABASE_URL must be persona_voice at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}/persona" ;;
esac
others="$(grep -lE 'postgresql\+psycopg://(persona|persona_app|persona_platform):' "${OP_ENV_DIR}"/*.env 2>/dev/null | xargs -r -n1 basename)"
[ -z "${others}" ] && ok "no other database role's credential on this host" \
  || bad "another role's DSN is on this host: $(echo ${others})"

# The Clerk PEM must be the production instance's; the edition must not be overridable.
if grep -l 'clerk\.accounts\.dev' "${OP_ENV_DIR}"/*.env >/dev/null 2>&1; then
  bad "an env file names a *.clerk.accounts.dev (development) Clerk instance"
else
  ok "no development Clerk instance named"
fi
# docker-compose.voice.yml pins PERSONA_EDITION=cloud; an env file setting it is a mistake
# worth stopping for (the community edition skips auth, ownership and credit checks).
if grep -lE '^PERSONA_EDITION=' "${OP_ENV_DIR}"/*.env >/dev/null 2>&1; then
  bad "an env file sets PERSONA_EDITION: remove it (compose pins cloud)"
else
  ok "no env file sets PERSONA_EDITION"
fi

# LiveKit: the SFU's key pair is the one voice signs tokens with.
case ",${OP_COMPOSE_PROFILES:-}," in
  *,selfhosted-livekit,*)
    keys="$(env_value livekit.env LIVEKIT_KEYS)"
    pair="$(env_value voice.env PERSONA_VOICE_LIVEKIT_API_KEY): $(env_value voice.env PERSONA_VOICE_LIVEKIT_API_SECRET)"
    [ -n "${keys}" ] && [ "${keys}" = "${pair}" ] && ok "LiveKit's key pair matches voice's" \
      || bad "livekit.env LIVEKIT_KEYS differs from voice.env's key and secret"
    [ "$(env_value voice.env PERSONA_VOICE_LIVEKIT_URL)" = "wss://${OP_LIVEKIT_HOST}" ] \
      && ok "voice hands out wss://${OP_LIVEKIT_HOST}" \
      || bad "voice.env PERSONA_VOICE_LIVEKIT_URL is not wss://${OP_LIVEKIT_HOST}"
    node_ip="$(env_value livekit.env LIVEKIT_NODE_IP)"
    recorded="$(tr -d '[:space:]' < /etc/open-persona/public-ipv4 2>/dev/null || true)"
    if [ -z "${recorded}" ]; then
      bad "no /etc/open-persona/public-ipv4 (provision.sh --public-ipv4): LiveKit's NODE_IP cannot be checked"
    elif [ "${node_ip}" = "${recorded}" ]; then
      ok "LiveKit advertises the recorded public IPv4"
    else
      bad "livekit.env LIVEKIT_NODE_IP is not the recorded public IPv4 ${recorded}"
    fi
    ;;
  *) warn "LiveKit is not run here (OP_COMPOSE_PROFILES): voice must point at LiveKit Cloud" ;;
esac

[ "${ENV_ONLY}" = 1 ] && { [ "${fails}" = 0 ] && exit 0 || exit 1; }

# --- alerts and the kit's timer -------------------------------------------------------------
if [ -s "${OP_ALERT_DIR}/ALERTS" ]; then
  bad "$(wc -l < "${OP_ALERT_DIR}/ALERTS") unacknowledged alert(s) in ${OP_ALERT_DIR}/ALERTS (bin/alert.sh --ack once handled)"
else
  ok "no unacknowledged alerts"
fi
# The only timer here: the disk check. Backups and the erasure check belong to the core.
if systemctl is-enabled --quiet open-persona-diskcheck.timer 2>/dev/null \
    && systemctl is-active --quiet open-persona-diskcheck.timer; then
  ok "open-persona-diskcheck.timer enabled and active"
else
  bad "open-persona-diskcheck.timer is not enabled and active"
fi

# --- the host, as provision.sh left it -------------------------------------------------------
[ "$(uname -m)" = "${OP_EXPECT_ARCH:-$(uname -m)}" ] \
  && ok "architecture $(uname -m) (profile ${OP_HOST_PROFILE})" \
  || bad "profile ${OP_HOST_PROFILE} expects ${OP_EXPECT_ARCH}, this host is $(uname -m)"
voice_owner="$(stat -c '%u' "${OP_DATA_DIR:-/srv/open-persona}/voice" 2>/dev/null || true)"
[ "${voice_owner}" = "${OP_DATA_UID:-}" ] \
  && ok "the model cache directory belongs to uid ${OP_DATA_UID}" \
  || bad "${OP_DATA_DIR:-/srv/open-persona}/voice is owned by '${voice_owner}', want ${OP_DATA_UID:-unset}"
[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] \
  && ok "clock synchronised" || bad "the clock is not NTP-synchronised: JWT and LiveKit tokens depend on it"
for unit in docker.service "wg-quick@${OP_WG_INTERFACE}.service" open-persona-metadata-block.service; do
  systemctl is-enabled --quiet "${unit}" 2>/dev/null \
    && ok "${unit} starts at boot" || bad "${unit} is not enabled: a reboot or a Spot eviction would not bring it back"
done
if systemctl show -p After docker.service 2>/dev/null | grep -q "wg-quick@${OP_WG_INTERFACE}.service"; then
  ok "Docker starts after the tunnel"
else
  bad "docker.service is not ordered after wg-quick@${OP_WG_INTERFACE} (sudo bin/voicelink.sh up)"
fi

# --- the voice link -----------------------------------------------------------------------
tunnel_carries "${OP_WG_VOICE_ADDRESS}" && ok "${OP_WG_INTERFACE} up with ${OP_WG_VOICE_ADDRESS}" \
  || bad "${OP_WG_INTERFACE} is down or lacks ${OP_WG_VOICE_ADDRESS}"
if timeout 5 bash -c ": > /dev/tcp/${OP_WG_CORE_ADDRESS}/${OP_PGLINK_PORT}" 2>/dev/null; then
  ok "pglink answers at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}"
else
  bad "pglink does not answer at ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}"
fi

# --- firewall: exactly the allowed rules ------------------------------------------------------
# 22 only from the admin CIDRs (provision.sh --ssh-from), the web edge, LiveKit's media. No
# WireGuard port: this host dials the tunnel and opens none.
ALLOWED_UFW="22/tcp 80/tcp 443/tcp 7881/tcp 7882/udp"
ufw_out="$(sudo ufw status 2>&1 || true)"
if has "${ufw_out}" "Status: active"; then
  ok "ufw active"
  for rule in ${ALLOWED_UFW}; do
    if hasE "${ufw_out}" "^${rule} "; then ok "ufw allows ${rule}"; else bad "ufw does not allow ${rule}"; fi
  done
  extra="$(awk 'NR>4 && NF {print $1}' <<<"${ufw_out}" | sort -u | grep -vxE "$(tr ' ' '|' <<<"${ALLOWED_UFW}")" || true)"
  [ -z "${extra}" ] && ok "ufw opens nothing else" || bad "ufw opens rules outside the allowlist: $(echo ${extra})"
  if hasE "${ufw_out}" '^22/tcp( \(v6\))? +(ALLOW|LIMIT)( IN)? +Anywhere'; then
    bad "ufw admits SSH from anywhere: only the admin CIDRs (provision.sh --ssh-from)"
  else
    ok "SSH admitted from the admin CIDRs only"
  fi
else
  bad "ufw is not active"
fi

# --- listeners: nothing public that is not on the list ------------------------------------
# LiveKit (host network) binds its HTTP port 7880 on every interface; ufw keeps it closed, and
# Caddy reaches it on 127.0.0.1. Voice's 8001 is published on 127.0.0.1 only.
ALLOWED_TCP="22 80 443 7880 7881"
ALLOWED_UDP="68 443 546 7882"
public_ports() {  # public_ports <ss flags>
  ss -H "$1" | awk '{print $4}' \
    | grep -vE '^(127\.[0-9.]+(%lo)?|\[::1\](%lo)?|\[::ffff:127\.[0-9.]+\]):' \
    | sed -E 's/.*:([0-9]+)$/\1/' | sort -un
}
for pair in "tcp:-ltn:${ALLOWED_TCP}" "udp:-lun:${ALLOWED_UDP}"; do
  proto="${pair%%:*}"; rest="${pair#*:}"; flags="${rest%%:*}"; allowed="${rest#*:}"
  unexpected=""
  for port in $(public_ports "${flags}"); do
    grep -qw "${port}" <<<"${allowed}" || unexpected="${unexpected} ${port}"
  done
  [ -z "${unexpected}" ] && ok "public ${proto} listeners all on the allowlist" \
    || bad "public ${proto} listener(s) outside the allowlist:${unexpected}"
done
tcp_out="$(ss -ltn)"
hasE "${tcp_out}" '127\.0\.0\.1:8001 ' && ok "voice on 127.0.0.1:8001" || bad "voice on 127.0.0.1:8001: not listening"
hasE "${tcp_out}" ':443 ' && ok "caddy on :443" || bad "caddy on :443: not listening"

# --- published ports -----------------------------------------------------------------------
ports_out="$(docker ps --format '{{.Ports}}' 2>&1)" || bad "docker ps failed"
if hasE "${ports_out}" '0\.0\.0\.0:|\[::\]:'; then
  bad "a container publishes on a public address (Docker bypasses ufw)"
else
  ok "no container publishes on a public address"
fi

# --- containers: DNS works, the metadata service does not (A16) -------------------------
probe_image="open-persona/voice:${OP_IMAGE_TAG:-current}"
if docker image inspect "${probe_image}" >/dev/null 2>&1; then
  probe_net="op-preflight-$$"
  if docker network create "${probe_net}" >/dev/null 2>&1; then
    probe() {
      docker run --rm --network "${probe_net}" --cap-drop ALL -e HOME=/tmp "${probe_image}" \
        python -c "$1" >/dev/null 2>&1
    }
    probe "import socket; socket.getaddrinfo('github.com', 443)" \
      && ok "a container resolves public names" || bad "a container cannot resolve public names"
    probe "import socket, sys; s = socket.socket(); s.settimeout(3); sys.exit(0 if s.connect_ex(('169.254.169.254', 80)) != 0 else 1)" \
      && ok "a container cannot reach the metadata service" \
      || bad "a container reaches 169.254.169.254:80 (open-persona-metadata-block.service)"
    probe "import socket, sys; s = socket.socket(); s.settimeout(3); sys.exit(0 if s.connect_ex(('168.63.129.16', 80)) != 0 else 1)" \
      && ok "a container cannot reach Azure's WireServer" \
      || bad "a container reaches 168.63.129.16:80 (bin/container_firewall.sh)"
    docker network rm "${probe_net}" >/dev/null 2>&1 || warn "could not remove the probe network ${probe_net}"
  else
    bad "could not create a probe network"
  fi
else
  warn "no ${probe_image} yet (deploy first): container DNS and the metadata block not checked"
fi

# --- DNS points here --------------------------------------------------------------------
ip4="$(tr -d '[:space:]' < /etc/open-persona/public-ipv4 2>/dev/null || true)"
for host in "${OP_VOICE_HOST}" "${OP_LIVEKIT_HOST}"; do
  resolved="$(getent ahostsv4 "${host}" | awk 'NR==1 {print $1}' || true)"
  if [ -n "${ip4}" ] && [ "${resolved}" = "${ip4}" ]; then ok "${host} -> this host"
  else warn "${host} resolves to '${resolved:-nothing}', not this host (${ip4:-unrecorded})"; fi
done

[ "${fails}" = 0 ] && { echo "preflight_voice: all checks passed"; exit 0; }
echo "preflight_voice: ${fails} check(s) failed" >&2
exit 1

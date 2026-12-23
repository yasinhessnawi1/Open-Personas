#!/usr/bin/env bash
# Open Persona: checks before (and after) bringing the stack up on the core host.
#
#   bin/preflight.sh --env-only   env files present, private, complete, roles separated,
#                                 and a warning when no alert notifier is set or the
#                                 installed alert unit is not the kit's
#                                 (bin/deploy.sh runs this)
#   bin/preflight.sh              also: the host as provision.sh left it (architecture,
#                                 block volume, Docker's data root, the data uid, Oracle's
#                                 firewall handed to ufw, masked units, swap, clock),
#                                 alerts, database roles, firewall and listener allowlists,
#                                 published ports, DNS, and the voice link when the profile
#                                 runs pglink (the tunnel, pglink on the tunnel address
#                                 only, persona_voice)
#
# The voice host has its own: bin/preflight_voice.sh.
#
# Prints names and states only, never a value. Exit 1 on any failed check.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
OP_ALERT_DIR="${OP_ALERT_DIR:-/var/lib/open-persona/alerts}"
OP_SYSTEMD_DIR="${OP_SYSTEMD_DIR:-/etc/systemd/system}"
ENV_ONLY=0
# shellcheck source=lib/compose.sh
. "${SCRIPT_DIR}/lib/compose.sh"
require_role core
[ "${1:-}" = "--env-only" ] && ENV_ONLY=1

fails=0
ok()   { echo "preflight: ok    $*"; }
bad()  { echo "preflight: FAIL  $*" >&2; fails=$((fails + 1)); }
warn() { echo "preflight: warn  $*" >&2; }
# Output is captured once and searched from a here-string: with pipefail,
# `cmd | grep -q` can report failure when grep exits early and cmd gets SIGPIPE.
has()  { grep -q "$2" <<<"$1"; }
hasE() { grep -qE "$2" <<<"$1"; }
dsn_user() { sed -n "s|^$2='\{0,1\}postgresql+psycopg://\([a-z_]*\):.*|\1|p" "${OP_ENV_DIR}/$1" 2>/dev/null; }

# --- env files ------------------------------------------------------------------------
# The core host runs no voice: voice.env and livekit.env belong to the voice host.
required="common api postgres migrate caddy alert"
for f in ${required}; do
  path="${OP_ENV_DIR}/${f}.env"
  if [ ! -f "${path}" ]; then bad "${f}.env missing"; continue; fi
  mode="$(stat -c '%a' "${path}")"
  [ "${mode}" = "600" ] || bad "${f}.env mode is ${mode}, want 600"
  # Any token left means a value nobody has supplied yet.
  left="$(grep -oE '^[A-Z][A-Z0-9_]*=.*__(OWNER|OWNER_CLERK_PROD|GITHUB_PRODUCTION|MISSING_FROM_DOTENV|LIVEKIT_[A-Z_]+|GEN_[A-Z0-9_]+|FROM_ENV[A-Z0-9_:]*)__' "${path}" | cut -d= -f1)"
  if [ -n "${left}" ]; then
    bad "${f}.env still has unresolved values: $(echo ${left})"
  else
    ok "${f}.env complete"
  fi
done

# Database roles, by DSN: the superuser only in migrate.env (the one-shot migration),
# the api's cross-tenant engines on persona_platform, its request path on persona_app.
[ "$(dsn_user api.env DATABASE_URL)" = "persona_platform" ] \
  && ok "api DATABASE_URL is persona_platform" || bad "api.env DATABASE_URL must use persona_platform"
[ "$(dsn_user api.env APP_DATABASE_URL)" = "persona_app" ] \
  && ok "api APP_DATABASE_URL is persona_app" || bad "api.env APP_DATABASE_URL must use persona_app"
[ "$(dsn_user migrate.env DATABASE_URL)" = "persona" ] \
  && ok "migrate.env holds the superuser DSN" || bad "migrate.env DATABASE_URL must use the superuser persona"
superuser_files="$(grep -l 'postgresql+psycopg://persona:' "${OP_ENV_DIR}"/*.env 2>/dev/null | xargs -r -n1 basename | grep -vx migrate.env)"
[ -z "${superuser_files}" ] || bad "the superuser DSN appears outside migrate.env: $(echo ${superuser_files})"

# A development Clerk instance in production would let anyone with a dev account sign in.
if grep -l 'clerk\.accounts\.dev' "${OP_ENV_DIR}"/*.env >/dev/null 2>&1; then
  bad "an env file names a *.clerk.accounts.dev (development) Clerk instance"
else
  ok "no development Clerk instance named"
fi

grep -q "^PERSONA_INITIATIVE_ENABLED='\?false'\?$" "${OP_ENV_DIR}/api.env" 2>/dev/null \
  && ok "initiative OFF (owner condition)" || warn "PERSONA_INITIATIVE_ENABLED is not false: was the A5-R-1 re-run green and did the owner say so?"
grep -q "^PERSONA_ALLOW_PER_TENANT_MCP='\?0'\?$" "${OP_ENV_DIR}/api.env" 2>/dev/null \
  && ok "per-tenant MCP OFF" || warn "PERSONA_ALLOW_PER_TENANT_MCP is not 0: is its runtime (the MCP seam) deployed?"
# Account deletion (R9-284 T9). Its two Clerk keys carry __OWNER_CLERK_PROD__ in the template,
# so the unresolved-token check above blocks until each is pasted or deliberately set empty.
# Set empty, the feature is off (every deletion answers 503): warned here like the flags above.
for key in PERSONA_CLERK_SECRET_KEY PERSONA_CLERK_WEBHOOK_SECRET; do
  grep -qE "^${key}='?[^'[:space:]]+" "${OP_ENV_DIR}/api.env" 2>/dev/null \
    && ok "${key} set" || warn "${key} is empty: account deletion answers 503 until it is set"
done
# The notifier (R9-380): without one an alert never leaves this host. bin/alert.sh says
# whether it reads one. A warning, never a failure.
if OP_ENV_DIR="${OP_ENV_DIR}" "${SCRIPT_DIR}/alert.sh" --configured; then
  ok "alert notifier set (OP_ALERT_CMD; prove it with bin/alert.sh --test)"
else
  warn "no notifier is set: OP_ALERT_CMD in alert.env is empty, so alerts stay on this host" \
    "(set one, then bin/alert.sh --test; RUNBOOK.md, 'Alerts')"
fi
# The alert unit as installed (R9-380): only provision.sh installs units, so a host keeps
# an older one, whose alerts carry no reason, until it is copied again (RUNBOOK.md, 'Alerts').
alert_unit="open-persona-alert@.service"
if [ -e "${OP_SYSTEMD_DIR}/${alert_unit}" ] \
    && ! cmp -s "${OP_SYSTEMD_DIR}/${alert_unit}" "${KIT_DIR}/systemd/${alert_unit}"; then
  warn "the installed ${alert_unit} differs from the kit's: alerts carry no reason until it is" \
    "updated (sudo install -m 0644 ${KIT_DIR}/systemd/${alert_unit} ${OP_SYSTEMD_DIR}/ &&" \
    "sudo systemctl daemon-reload, or re-run provision.sh; RUNBOOK.md, 'Alerts')"
fi
if grep -qE '^(FLY_API_TOKEN|PERSONA_MCP_RUNTIME_FLY_APP)=' "${OP_ENV_DIR}"/*.env 2>/dev/null; then
  bad "a Fly MCP runtime setting is present; its Fly app no longer exists"
fi
# The voice link, only where this host opted in: persona_voice's password is generated
# here (bin/fill_generated.sh). Without the opt-in nothing about the link is checked.
if voice_link_wanted; then
  grep -q '^PERSONA_VOICE_DB_PASSWORD=' "${OP_ENV_DIR}/postgres.env" 2>/dev/null \
    && ok "postgres.env holds persona_voice's password" \
    || bad "the voice link is enabled (${VOICELINK_FLAG}) but postgres.env lacks PERSONA_VOICE_DB_PASSWORD:" \
      "add the line PERSONA_VOICE_DB_PASSWORD=__GEN_VOICE_DB_PASSWORD__, then run bin/fill_generated.sh" \
      "and bin/restore.sh --roles-only (RUNBOOK.md, 'Phase B: the voice host', O4)"
fi

[ "${ENV_ONLY}" = 1 ] && { [ "${fails}" = 0 ] && exit 0 || exit 1; }

# --- alerts ----------------------------------------------------------------------------
if [ -s "${OP_ALERT_DIR}/ALERTS" ]; then
  bad "$(wc -l < "${OP_ALERT_DIR}/ALERTS") unacknowledged alert(s) in ${OP_ALERT_DIR}/ALERTS (bin/alert.sh --ack once handled)"
else
  ok "no unacknowledged alerts"
fi

# --- the kit's timers: each enabled and active, or its job (and its alert) never runs -------
for timer in "${KIT_DIR}"/systemd/*.timer; do
  name="$(basename "${timer}")"
  if systemctl is-enabled --quiet "${name}" 2>/dev/null && systemctl is-active --quiet "${name}"; then
    ok "${name} enabled and active"
  else
    bad "${name} is not enabled and active (sudo systemctl enable --now ${name})"
  fi
done

# --- the host, as provision.sh left it (the host profile) ---------------------------------
[ "$(uname -m)" = "${OP_EXPECT_ARCH:-$(uname -m)}" ] \
  && ok "architecture $(uname -m) (profile ${OP_HOST_PROFILE})" \
  || bad "profile ${OP_HOST_PROFILE} expects ${OP_EXPECT_ARCH}, this host is $(uname -m)"
if [ -n "${OP_DATA_MOUNT:-}" ]; then
  if mountpoint -q "${OP_DATA_MOUNT}"; then ok "block volume mounted at ${OP_DATA_MOUNT}"
  else bad "${OP_DATA_MOUNT} is not mounted: the block volume is missing"; fi
fi
docker_root="$(docker info --format '{{.DockerRootDir}}' 2>/dev/null || true)"
[ "${docker_root}" = "${OP_DOCKER_DATA_ROOT:-/var/lib/docker}" ] \
  && ok "Docker's data root is ${docker_root}" \
  || bad "Docker's data root is '${docker_root}', the profile says ${OP_DOCKER_DATA_ROOT:-/var/lib/docker}"
# containerd's root (R9-289, review L2). `containerd config dump` re-reads the config file with
# containerd's defaults (not the running daemon's state), which is what it starts with next.
# containerd 2.x prints the root in single quotes, 1.x in double quotes: both are read.
if [ -n "${OP_CONTAINERD_ROOT:-}" ]; then
  containerd_root="$(sudo containerd config dump 2>/dev/null \
    | sed -n -e "s/^root = '\\(.*\\)'\$/\\1/p" -e 's/^root = "\(.*\)"$/\1/p' \
    | head -n 1 || true)"
  [ "${containerd_root}" = "${OP_CONTAINERD_ROOT}" ] \
    && ok "containerd's root is ${containerd_root}" \
    || bad "containerd's root is '${containerd_root}', the profile says ${OP_CONTAINERD_ROOT} (RUNBOOK.md, containerd's root)"
fi
data_owner="$(stat -c '%u' "${OP_DATA_DIR:-/srv/open-persona}/persona" 2>/dev/null || true)"
[ "${data_owner}" = "${OP_DATA_UID:-}" ] \
  && ok "api data owned by the data uid ${OP_DATA_UID}" \
  || bad "api data is owned by uid '${data_owner}', the profile's OP_DATA_UID is ${OP_DATA_UID:-unset}"
if [ "${OP_ORACLE_FIREWALL:-0}" = 1 ]; then
  # Oracle's image REJECTs every inbound port but 22 ahead of ufw; provision removes it.
  input_rules="$(sudo iptables -S INPUT 2>&1 || true)"
  if has "${input_rules}" "icmp-host-prohibited"; then
    bad "Oracle's INPUT REJECT (icmp-host-prohibited) is loaded: 80 and 443 stay closed (re-run provision.sh)"
  else
    ok "no Oracle INPUT REJECT ahead of ufw"
  fi
  if sudo iptables -S InstanceServices >/dev/null 2>&1; then
    ok "InstanceServices chain present (non-root kept off iSCSI and metadata)"
  else
    bad "the InstanceServices chain is missing from the running firewall (/etc/ufw/before.rules)"
  fi
fi
for prefix in ${OP_DISABLE_UNIT_PREFIXES//,/ }; do
  active="$(systemctl list-units --no-legend --state=active "${prefix}*" 2>/dev/null | awk '{print $1}')"
  [ -z "${active}" ] && ok "no ${prefix} unit running" || bad "masked unit(s) running: $(echo ${active})"
done
if [ "${OP_SWAP_GB:-0}" -gt 0 ]; then
  [ -n "$(swapon --show=NAME --noheadings 2>/dev/null)" ] && ok "swap active" || warn "no swap active"
fi
[ "$(timedatectl show -p NTPSynchronized --value 2>/dev/null)" = yes ] \
  && ok "clock synchronised" || warn "the clock is not NTP-synchronised (chronyc sources)"

# --- database roles, live -----------------------------------------------------------------
roles="$(compose exec -T postgres psql -U persona -d persona -X -q -t -A -F '|' \
  -c "SELECT rolname, rolsuper, rolbypassrls FROM pg_roles WHERE rolname IN ('persona_app', 'persona_platform')" 2>/dev/null)"
has "${roles}" "persona_app|f|f" && ok "persona_app: not superuser, RLS enforced" || bad "persona_app is missing, a superuser, or bypasses RLS"
has "${roles}" "persona_platform|f|t" && ok "persona_platform: not superuser" || bad "persona_platform is missing or a superuser"
if voice_link_wanted; then
  voice_role="$(compose exec -T postgres psql -U persona -d persona -X -q -t -A -F '|' -c \
    "SELECT rolsuper, rolbypassrls, pg_has_role('persona_voice', 'persona_app', 'MEMBER') FROM pg_roles WHERE rolname = 'persona_voice'" \
    </dev/null 2>/dev/null)"
  [ "${voice_role}" = "f|f|t" ] && ok "persona_voice: not superuser, RLS enforced, member of persona_app" \
    || bad "persona_voice is missing or wrong (bin/restore.sh --roles-only)"
fi

# --- the voice link: the tunnel, and Docker after it ------------------------------------------
if voice_link_wanted; then
  tunnel_carries "${OP_WG_CORE_ADDRESS}" && ok "${OP_WG_INTERFACE} up with ${OP_WG_CORE_ADDRESS}" \
    || bad "${OP_WG_INTERFACE} is down or lacks ${OP_WG_CORE_ADDRESS} (sudo bin/voicelink.sh up)"
  systemctl is-enabled --quiet "wg-quick@${OP_WG_INTERFACE}.service" 2>/dev/null \
    && ok "the tunnel starts at boot" || bad "wg-quick@${OP_WG_INTERFACE} is not enabled"
  systemctl show -p After docker.service 2>/dev/null | grep -q "wg-quick@${OP_WG_INTERFACE}.service" \
    && ok "Docker starts after the tunnel" \
    || bad "docker.service is not ordered after the tunnel: pglink would fail to bind at boot"
fi

# --- firewall: exactly the allowed rules ---------------------------------------------------
ALLOWED_UFW="22/tcp 80/tcp 443/tcp"
# The voice link adds the WireGuard port, from the voice host's address only (checked below).
voice_link_wanted && ALLOWED_UFW="${ALLOWED_UFW} ${OP_WG_PORT}/udp"
ufw_out="$(sudo ufw status 2>&1 || true)"
if has "${ufw_out}" "Status: active"; then
  ok "ufw active"
  for rule in ${ALLOWED_UFW}; do
    if hasE "${ufw_out}" "^${rule} "; then ok "ufw allows ${rule}"; else bad "ufw does not allow ${rule}"; fi
  done
  # Every rule line starts with its port/proto; anything not on the list is a finding.
  extra="$(awk 'NR>4 && NF {print $1}' <<<"${ufw_out}" | sort -u | grep -vxE "$(tr ' ' '|' <<<"${ALLOWED_UFW}")" || true)"
  [ -z "${extra}" ] && ok "ufw opens nothing else" || bad "ufw opens rules outside the allowlist: $(echo ${extra})"
  if voice_link_wanted && hasE "${ufw_out}" "^${OP_WG_PORT}/udp( \(v6\))? +ALLOW( IN)? +Anywhere"; then
    bad "ufw admits the WireGuard port from anywhere: only the voice host's IPv4 (bin/voicelink.sh up)"
  fi
else
  bad "ufw is not active"
fi

# --- listeners: nothing public that is not on the list ------------------------------------
# Public (non-loopback) listeners allowed: ssh, caddy (80, 443 tcp; 443 udp is HTTP/3, which
# ufw does not open) and DHCP clients. Nothing else, rpcbind (111) included.
ALLOWED_TCP="22 80 443"
ALLOWED_UDP="68 443 546"
# The WireGuard socket listens on every address; ufw admits only the voice host to it.
voice_link_wanted && ALLOWED_UDP="${ALLOWED_UDP} ${OP_WG_PORT}"
# A listener on the tunnel's own address (pglink) is not public: the tunnel is the only way
# to it. Checked on its own below.
tunnel_listener="none:"
voice_link_wanted && tunnel_listener="${OP_WG_CORE_ADDRESS}:"
public_ports() {  # public_ports <ss flags>
  ss -H "$1" | awk '{print $4}' \
    | grep -vE '^(127\.[0-9.]+(%lo)?|\[::1\](%lo)?|\[::ffff:127\.[0-9.]+\]):' \
    | awk -v t="${tunnel_listener}" 'index($0, t) != 1' \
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
listening() {  # listening <output> <pattern> <label>
  if hasE "$1" "$2"; then ok "$3"; else bad "$3: not listening"; fi
}
listening "${tcp_out}" '127\.0\.0\.1:8000 ' "api on 127.0.0.1:8000"
listening "${tcp_out}" ':443 ' "caddy on :443"
if voice_link_wanted; then
  pglink_listeners="$(ss -H -ltn "sport = :${OP_PGLINK_PORT}" | awk '{print $4}' | sort -u)"
  [ "${pglink_listeners}" = "${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT}" ] \
    && ok "pglink on ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT} only" \
    || bad "pglink listens on '$(echo ${pglink_listeners})', want ${OP_WG_CORE_ADDRESS}:${OP_PGLINK_PORT} only"
fi

# --- published ports -----------------------------------------------------------------------
ports_out="$(docker ps --format '{{.Ports}}' 2>&1)" || bad "docker ps failed"
# Every published port is on loopback or the tunnel's address, never 0.0.0.0 or [::].
if hasE "${ports_out}" '0\.0\.0\.0:|\[::\]:'; then
  bad "a container publishes on a public address (Docker bypasses ufw)"
else
  ok "no container publishes on a public address"
fi

# --- containers: DNS works, the metadata service does not --------------------------------
# A throwaway container from the api image, on a user network (Docker's embedded DNS only
# serves those). It must resolve a public name: on Oracle Docker forwards to the host's
# resolver 169.254.169.254 from the container's namespace, through DOCKER-USER. And it must
# NOT reach the metadata service on 169.254.169.254:80. Both are
# open-persona-metadata-block.service's job.
probe_image="open-persona/api:${OP_IMAGE_TAG:-current}"
if docker image inspect "${probe_image}" >/dev/null 2>&1; then
  probe_net="op-preflight-$$"
  if docker network create "${probe_net}" >/dev/null 2>&1; then
    probe() {  # probe <python code>: exit 0 means the code exited 0 in the container
      docker run --rm --network "${probe_net}" --cap-drop ALL --user "${OP_DATA_UID:-2001}" \
        -e HOME=/tmp "${probe_image}" python -c "$1" >/dev/null 2>&1
    }
    probe "import socket; socket.getaddrinfo('github.com', 443)" \
      && ok "a container resolves public names" \
      || bad "a container cannot resolve public names (DNS dropped in DOCKER-USER?)"
    probe "import socket, sys; s = socket.socket(); s.settimeout(3); sys.exit(0 if s.connect_ex(('169.254.169.254', 80)) != 0 else 1)" \
      && ok "a container cannot reach the metadata service" \
      || bad "a container reaches 169.254.169.254:80 (open-persona-metadata-block.service)"
    docker network rm "${probe_net}" >/dev/null 2>&1 || warn "could not remove the probe network ${probe_net}"
  else
    bad "could not create a probe network"
  fi
else
  warn "no ${probe_image} yet (deploy first): container DNS and the metadata block not checked"
fi

# --- DNS points here --------------------------------------------------------------------
# OCI NATs the public address to a private one on the interface, so the routing table
# cannot give it: provision.sh --public-ipv4 records it in /etc/open-persona/public-ipv4.
ip4="$(tr -d '[:space:]' < /etc/open-persona/public-ipv4 2>/dev/null || true)"
if [ -z "${ip4}" ]; then
  ip4="$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for (i=1;i<=NF;i++) if ($i=="src") {print $(i+1); exit}}' || true)"
  warn "no /etc/open-persona/public-ipv4 (provision.sh --public-ipv4): comparing DNS with ${ip4:-nothing}, which may be a private address"
fi
# The core host's names only (the host profile): voice. and livekit. point at the voice host.
for host in "${OP_API_HOST}" "${OP_CONNECTORS_HOST}"; do
  resolved="$(getent ahostsv4 "${host}" | awk 'NR==1 {print $1}' || true)"
  if [ "${resolved}" = "${ip4}" ]; then ok "${host} -> this host"
  else warn "${host} resolves to '${resolved:-nothing}', not this host (${ip4})"; fi
done

[ "${fails}" = 0 ] && { echo "preflight: all checks passed"; exit 0; }
echo "preflight: ${fails} check(s) failed" >&2
exit 1

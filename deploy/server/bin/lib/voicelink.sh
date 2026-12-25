# shellcheck shell=bash
# Open Persona: helpers for the voice link (ruling D6, task T13). Sourced by voicelink.sh and
# deploy_voice.sh, never run. Pure functions: nothing here touches the host, so the kit's
# tests run them as they are.

# valid_wg_public_key <key>: a WireGuard key is 32 bytes in base64, 44 characters ending in =.
valid_wg_public_key() {
  printf '%s' "$1" | grep -Eq '^[A-Za-z0-9+/]{43}=$'
}

# valid_public_ipv4 <address>: a dotted IPv4 that is not private, loopback or link-local.
valid_public_ipv4() {
  printf '%s' "$1" | grep -Eq '^[0-9]{1,3}(\.[0-9]{1,3}){3}$' || return 1
  case "$1" in
    10.* | 192.168.* | 172.1[6-9].* | 172.2[0-9].* | 172.3[0-1].* | 127.* | 169.254.* | 0.*) return 1 ;;
  esac
}

# render_wg_conf <template> <peer public key> [<peer public IPv4>]
# Prints the template with the profile's OP_WG_* values, the peer's public key and (the voice
# end only) the core host's IPv4. Refuses (status 1, a message on stderr) a malformed key or
# address, and any placeholder left unfilled. Never sees a private key.
render_wg_conf() {
  local template="$1" key="$2" peer_ip="${3:-}" out
  valid_wg_public_key "${key}" || { echo "voicelink: not a WireGuard public key" >&2; return 1; }
  if grep -q '__WG_PEER_IPV4__' "${template}"; then
    valid_public_ipv4 "${peer_ip}" \
      || { echo "voicelink: '${peer_ip}' is not the peer's public IPv4" >&2; return 1; }
  fi
  out="$(sed -e "s|__WG_CORE_ADDRESS__|${OP_WG_CORE_ADDRESS:-}|g" \
    -e "s|__WG_VOICE_ADDRESS__|${OP_WG_VOICE_ADDRESS:-}|g" \
    -e "s|__WG_PORT__|${OP_WG_PORT:-}|g" \
    -e "s|__WG_PEER_PUBLIC_KEY__|${key}|g" \
    -e "s|__WG_PEER_IPV4__|${peer_ip}|g" "${template}")" || return 1
  # An empty profile value leaves a line like `Address = /32`; a placeholder left is a typo.
  if printf '%s\n' "${out}" | grep -Eq '__WG_[A-Z0-9_]+__' \
      || printf '%s\n' "${out}" | grep -v '^#' | grep -Eq '= /32$|:$|= $'; then
    echo "voicelink: ${template##*/} has an unfilled value (the host profile's OP_WG_*)" >&2
    return 1
  fi
  printf '%s\n' "${out}"
}

# alembic_head <versions dir>: the one revision no other migration names as its down_revision.
# Prints nothing and fails when there is not exactly one (a branch, or no migrations).
alembic_head() {
  local heads
  heads="$(awk '
    /^revision = "/ { sub(/^revision = "/, ""); sub(/".*$/, ""); rev[$0] = 1 }
    /^down_revision = "/ { sub(/^down_revision = "/, ""); sub(/".*$/, ""); down[$0] = 1 }
    END { for (r in rev) if (!(r in down)) print r }
  ' "$1"/*.py)"
  [ -n "${heads}" ] && [ "$(printf '%s\n' "${heads}" | wc -l)" -eq 1 ] || return 1
  printf '%s\n' "${heads}"
}

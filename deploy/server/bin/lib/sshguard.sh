# shellcheck shell=bash
# Open Persona: will restricting SSH to the admin CIDRs lock out the session running this?
# Sourced by provision.sh (the voice host, --ssh-from), never run. Pure bash, IPv4 only, as
# --ssh-from is: scripts/tests/test_server_kit_voice.py runs it with who and ss stubbed.
#
# Under sudo, env_reset drops SSH_CLIENT, so the session's address comes from, in order:
# SSH_CLIENT (sudo -E, or root's own login), `who -m` (the login on this terminal: with
# --ips where coreutils has it, which Ubuntu 24.04's does not), then every established SSH
# peer on port 22. provision.sh runs under `set -euo pipefail`, which the process
# substitution in ssh_guard inherits, so every lookup tolerates failure: a failed one only
# moves on to the next. When none of them yields an address the guard fails closed, unless
# the operator says they are on the serial console (--console).

# ipv4_int <a.b.c.d>: the address as one integer, or failure for anything else.
ipv4_int() {
  local IFS=. octet
  # shellcheck disable=SC2086
  set -- $1
  [ $# = 4 ] || return 1
  for octet in "$@"; do
    case "${octet}" in '' | *[!0-9]*) return 1 ;; esac
    [ "${octet}" -le 255 ] || return 1
  done
  echo $(( ($1 << 24) + ($2 << 16) + ($3 << 8) + $4 ))
}

# ipv4_in_cidr <address> <cidr>: a bare address is a /32.
ipv4_in_cidr() {
  local ip net bits mask
  ip="$(ipv4_int "$1")" || return 1
  net="$(ipv4_int "${2%/*}")" || return 1
  bits=32
  [ "${2#*/}" = "$2" ] || bits="${2#*/}"
  case "${bits}" in '' | *[!0-9]*) return 1 ;; esac
  [ "${bits}" -le 32 ] || return 1
  mask=$(( bits == 0 ? 0 : (0xFFFFFFFF << (32 - bits)) & 0xFFFFFFFF ))
  [ $(( ip & mask )) = $(( net & mask )) ]
}

# who_session_address: the IPv4 address `who -m` gives for this terminal's login, or nothing.
# With --ips the last field is an address; without it (coreutils that lacks --ips) the
# parenthesised field is the host or address, used only when it is a dotted IPv4. A non-tty
# ssh command has no line at all.
who_session_address() {
  local line field=""
  if line="$(who -m --ips 2>/dev/null)"; then
    field="$(printf '%s\n' "${line}" | awk 'NF {print $NF; exit}')" || field=""
    field="${field#\(}"
    field="${field%\)}"
  elif line="$(who -m 2>/dev/null)"; then
    field="$(printf '%s\n' "${line}" | awk 'NF {print $NF; exit}')" || field=""
    case "${field}" in
      \(*\)) field="${field#\(}"; field="${field%\)}" ;;
      *) field="" ;;
    esac
  fi
  if ipv4_int "${field}" >/dev/null 2>&1; then
    printf '%s\n' "${field}"
  fi
  return 0
}

# ssh_session_addresses: where the SSH session running this may come from, one per line.
# Nothing printed means nothing found; it never fails, even under set -euo pipefail.
ssh_session_addresses() {
  local who_ip
  if [ -n "${SSH_CLIENT:-}" ]; then
    printf '%s\n' "${SSH_CLIENT%% *}"
    return 0
  fi
  who_ip="$(who_session_address)" || who_ip=""
  if [ -n "${who_ip}" ]; then
    printf '%s\n' "${who_ip}"
    return 0
  fi
  ss -Htn state established '( sport = :22 )' 2>/dev/null | awk '{print $4}' \
    | sed -E 's/:[0-9]+$//; s/^\[//; s/\]$//; s/^::ffff://' || true
  return 0
}

# ssh_guard <cidrs> <console 0|1>: 0 when the session comes from inside the CIDRs (or, with
# --console, when there is no SSH session to find); 1, with the reason on stderr, otherwise.
ssh_guard() {
  local cidrs="$1" console="$2" addr cidr seen=""
  while IFS= read -r addr; do
    ipv4_int "${addr}" >/dev/null 2>&1 || continue
    seen="${seen} ${addr}"
    for cidr in ${cidrs//,/ }; do
      if ipv4_in_cidr "${addr}" "${cidr}"; then
        echo "ssh guard: this session's address ${addr} is inside --ssh-from" >&2
        return 0
      fi
    done
  done < <(ssh_session_addresses)
  if [ -n "${seen}" ]; then
    echo "ssh guard: this SSH session comes from${seen}, outside --ssh-from: it would be locked out" >&2
    return 1
  fi
  if [ "${console}" = 1 ]; then
    echo "ssh guard: no SSH session found; --console given, so SSH is restricted unchecked" >&2
    return 0
  fi
  echo "ssh guard: cannot tell where this SSH session comes from (no SSH_CLIENT, no address" \
    "from who -m, no established peer on port 22): refusing to restrict SSH. On the serial" \
    "console, run again with --console" >&2
  return 1
}

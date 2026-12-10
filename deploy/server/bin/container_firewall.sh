#!/usr/bin/env bash
# Open Persona: the per-role container firewall in Docker's DOCKER-USER chain, next to the
# link-local block (bin/metadata_block.sh). Run by open-persona-metadata-block.service after
# metadata_block.sh whenever Docker (re)starts: DOCKER-USER does not survive a reboot.
#
#   core   traffic ARRIVING on the WireGuard tunnel (OP_WG_INTERFACE) reaches pglink's
#          container port, tcp 6432, and no other container: the voice host gets Postgres
#          through pglink and nothing else, even if another container ever published on the
#          tunnel's address. Harmless while the interface does not exist.
#   voice  containers cannot reach Azure's WireServer (168.63.129.16) on 80 and 32526, the
#          VM agent's and the extension channel's ports. Port 53 (Azure DNS, Docker's
#          upstream) stays open. Container traffic only: the host's own Azure agent does not
#          pass through DOCKER-USER and keeps reaching it.
#
# Every rule is a DROP, so their order does not matter and each is added once (-C first):
# a rerun changes nothing. Nothing removes them (no ExecStop, as for the metadata block).
# scripts/tests/test_server_kit_voice.py runs this against a fake iptables.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KIT_DIR="$(dirname "${SCRIPT_DIR}")"
# shellcheck source=lib/profile.sh
. "${SCRIPT_DIR}/lib/profile.sh"

# pglink's port inside its container (docker-compose.yml): what DOCKER-USER sees after DNAT.
PGLINK_CONTAINER_PORT=6432
WIRESERVER=168.63.129.16/32

ensure() {
  iptables -C DOCKER-USER "$@" 2>/dev/null || iptables -I DOCKER-USER 1 "$@"
}

case "${OP_HOST_ROLE:-core}" in
  core)
    tunnel="${OP_WG_INTERFACE:?the host profile sets no OP_WG_INTERFACE}"
    ensure -i "${tunnel}" ! -p tcp -j DROP
    ensure -i "${tunnel}" -p tcp ! --dport "${PGLINK_CONTAINER_PORT}" -j DROP
    ;;
  voice)
    ensure -d "${WIRESERVER}" -p tcp --dport 80 -j DROP
    ensure -d "${WIRESERVER}" -p tcp --dport 32526 -j DROP
    ;;
  *)
    echo "container_firewall: unknown OP_HOST_ROLE '${OP_HOST_ROLE}'" >&2
    exit 1
    ;;
esac

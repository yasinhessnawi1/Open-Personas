#!/usr/bin/env bash
# Open Persona: raise an alert. Called by systemd (open-persona-alert@.service, the
# OnFailure= of the backup, disk-check and erasure-check units) and usable by hand.
#
#   bin/alert.sh --unit <unit>        a systemd unit failed: record and notify, with the
#                                     reason the unit's own journal gives
#   bin/alert.sh <source> <message>   record and notify
#   bin/alert.sh --test               send one marked test line through the notifier only
#   bin/alert.sh --ack                acknowledge: move the marker aside once handled
#
# Every alert is appended to the marker file ${OP_ALERT_DIR}/ALERTS, which the login
# banner (/etc/update-motd.d/99-open-persona-alerts), bin/preflight.sh and bin/deploy.sh
# report until it is acknowledged. That marker is the default and always happens. If
# alert.env sets OP_ALERT_CMD (unquoted, '...' or "...", as render_env.py writes it; see
# lib/alert.sh), it also runs, as `sh -c "$OP_ALERT_CMD" alert "<the alert line>"`, so the
# line is "$1" inside the command: a webhook (curl to a chat or uptime service) or a mail
# command, the owner's choice (RUNBOOK.md, "Alerts"). A failing notifier is itself
# recorded in the marker; the marker never depends on the network or on the journal.
#
# The line leaves the host, so the reason it carries (R9-380) is only ever the failed run's
# last error line in the unit's own prefix (diskcheck:, backup:, erasurecheck:), on one
# line, printable ASCII only, at most 200 characters: never a tool's output or a
# traceback, which could hold a secret or user content.

set -uo pipefail
umask 007

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/alert.sh
. "${SCRIPT_DIR}/lib/alert.sh"
OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
OP_ALERT_DIR="${OP_ALERT_DIR:-/var/lib/open-persona/alerts}"
MARKER="${OP_ALERT_DIR}/ALERTS"
JOURNAL_TIMEOUT="${OP_ALERT_JOURNAL_TIMEOUT:-10}"

stamp() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(hostname)"; }

if [ "${1:-}" = "--ack" ]; then
  if [ -s "${MARKER}" ]; then
    mv "${MARKER}" "${OP_ALERT_DIR}/ACKED-$(date -u +%Y%m%dT%H%M%SZ)"
    echo "alert: acknowledged"
  else
    echo "alert: nothing to acknowledge"
  fi
  exit 0
fi

cmd="$(alert_cmd "${OP_ENV_DIR}/alert.env")"
NO_NOTIFIER="no notifier is set (OP_ALERT_CMD in ${OP_ENV_DIR}/alert.env is empty or missing)"

# --test: proves delivery. Nothing goes to the marker; a failure is said and exits 1.
if [ "${1:-}" = "--test" ]; then
  if [ -z "${cmd}" ]; then
    echo "alert: ${NO_NOTIFIER}: set one (RUNBOOK.md, 'Alerts')" >&2
    exit 1
  fi
  line="$(stamp) alert.sh: TEST alert, nothing failed: the notifier works"
  if ! timeout 30 sh -c "${cmd}" alert "${line}"; then
    echo "alert: the notifier command failed: the test line was not delivered" >&2
    exit 1
  fi
  echo "alert: test line sent: ${line}"
  exit 0
fi

# unit_reason <unit>: the failed run's last error line in the unit's own prefix (see the
# header), or nothing when the journal cannot say within JOURNAL_TIMEOUT seconds.
unit_reason() {
  local unit="$1" prefix id match
  prefix="${unit#open-persona-}"
  prefix="${prefix%.service}"
  case "${prefix}" in diskcheck | backup | erasurecheck) ;; *) return 0 ;; esac
  command -v journalctl >/dev/null 2>&1 || return 0
  id="$(timeout 5 systemctl show -p InvocationID --value "${unit}" 2>/dev/null)" || id=""
  case "${id}" in
    '' | *[!0-9a-f]*) match="--unit=${unit}" ;;
    *) match="_SYSTEMD_INVOCATION_ID=${id}" ;;
  esac
  timeout "${JOURNAL_TIMEOUT}" journalctl --no-pager -q -o cat -p err "${match}" 2>/dev/null \
    | LC_ALL=C tr -cd '\012\040-\176' \
    | grep -a "^${prefix}: " | tail -n 1 | cut -c 1-200
}

if [ "${1:-}" = "--unit" ]; then
  unit="${2:-}"
  case "${unit}" in
    '' | *[!A-Za-z0-9@._:-]*) unit="(a unit with an unusable name)"; reason="" ;;
    *) reason="$(unit_reason "${unit}")" || reason="" ;;
  esac
  source_name="${unit}"
  message="systemd unit ${unit} failed: ${reason:-no reason in its journal}; see: journalctl -u ${unit}"
else
  source_name="${1:-manual}"
  message="${2:-no message}"
fi
line="$(stamp) ${source_name}: ${message}"
mkdir -p "${OP_ALERT_DIR}"
printf '%s\n' "${line}" >> "${MARKER}"
echo "alert: recorded: ${line}" >&2

if [ -z "${cmd}" ]; then
  echo "alert: ${NO_NOTIFIER}: this alert stays on this host" >&2
elif ! timeout 30 sh -c "${cmd}" alert "${line}"; then
  printf '%s\n' "$(stamp) alert.sh: the notifier command failed" >> "${MARKER}"
fi
exit 0

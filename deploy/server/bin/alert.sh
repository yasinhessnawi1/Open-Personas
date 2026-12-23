#!/usr/bin/env bash
# Open Persona: raise an alert. Called by systemd (open-persona-alert@.service, the
# OnFailure= of the backup, disk-check and erasure-check units) and usable by hand.
#
#   bin/alert.sh --unit <unit>        a systemd unit failed: record and notify, with the
#                                     reason the unit's own journal gives
#   bin/alert.sh <source> <message>   record and notify
#   bin/alert.sh --test               send one marked test line through the notifier only
#   bin/alert.sh --configured         exit 0 when a notifier is set, 1 when not (preflight)
#   bin/alert.sh --ack                acknowledge: move the marker aside once handled
#
# Every alert is appended to the marker file ${OP_ALERT_DIR}/ALERTS, which the login
# banner (/etc/update-motd.d/99-open-persona-alerts), bin/preflight.sh and bin/deploy.sh
# report until it is acknowledged. That marker is the default and always happens. If
# alert.env sets OP_ALERT_CMD (unquoted, '...' or "...", as render_env.py writes it; see
# alert_cmd below), it also runs, as `sh -c "$OP_ALERT_CMD" alert "<the alert line>"`, so the
# line is "$1" inside the command: a webhook (curl to a chat or uptime service) or a mail
# command, the owner's choice (RUNBOOK.md, "Alerts"). A failing notifier is itself
# recorded in the marker; the marker never depends on the network or on the journal.
#
# The line leaves the host, so the reason it carries (R9-380) is only ever the failed run's
# last error line in the unit's own prefix (diskcheck:, backup:, erasurecheck:), on one
# line, printable ASCII only, at most 200 characters: never a tool's output or a
# traceback, which could hold a secret or user content.
#
# alert.sh is self-contained, as it was before R9-380: a missing or broken bin/lib never
# keeps an alert from the marker or from the notifier.

set -uo pipefail
umask 007

OP_ENV_DIR="${OP_ENV_DIR:-/opt/open-persona/env}"
OP_ALERT_DIR="${OP_ALERT_DIR:-/var/lib/open-persona/alerts}"
MARKER="${OP_ALERT_DIR}/ALERTS"
JOURNAL_TIMEOUT="${OP_ALERT_JOURNAL_TIMEOUT:-10}"

stamp() { echo "$(date -u +%Y-%m-%dT%H:%M:%SZ) $(hostname)"; }

# alert_cmd <alert.env>: prints the command OP_ALERT_CMD holds, read the way render_env.py
# writes it and Compose reads it: unquoted; '...' literally; "..." with \\, \" and \n
# unescaped and $$ read as $. A CR and blanks at the end of the line are dropped. Prints
# nothing when the file or the setting is missing or empty, '' and "" included: then there
# is no notifier.
alert_cmd() {
  local value
  [ -r "$1" ] || return 0
  value="$(sed -n 's/^OP_ALERT_CMD=//p' "$1" | tail -n 1)"
  value="${value%$'\r'}"
  value="${value%"${value##*[![:blank:]]}"}"
  case "${value}" in
    \'*\') value="${value:1:${#value}-2}" ;;
    \"*\") value="$(alert_unescape "${value:1:${#value}-2}")" ;;
  esac
  printf '%s' "${value}"
}

# alert_unescape <text>: a double-quoted value's inside, unescaped (see alert_cmd).
alert_unescape() {
  local s="$1" out="" c i=0
  while [ "${i}" -lt "${#s}" ]; do
    c="${s:i:1}"
    if [ "${c}" = "\\" ] && [ $((i + 1)) -lt "${#s}" ]; then
      i=$((i + 1))
      c="${s:i:1}"
      case "${c}" in
        n) c=$'\n' ;;
        "\\" | '"') ;;
        *) c="\\${c}" ;;
      esac
    elif [ "${c}" = '$' ] && [ "${s:i+1:1}" = '$' ]; then
      i=$((i + 1))
    fi
    out+="${c}"
    i=$((i + 1))
  done
  printf '%s' "${out}"
}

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

if [ "${1:-}" = "--configured" ]; then
  [ -n "${cmd}" ]
  exit
fi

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

# invocation_id <text>: true for a systemd invocation id, 32 lowercase hex digits.
invocation_id() {
  [ "${#1}" -eq 32 ] && case "$1" in *[!0-9a-f]*) false ;; esac
}

# unit_reason <unit>: the failed run's last error line in the unit's own prefix (see the
# header), or nothing when the journal cannot say within JOURNAL_TIMEOUT seconds.
unit_reason() {
  local unit="$1" prefix id
  prefix="${unit#open-persona-}"
  prefix="${prefix%.service}"
  case "${prefix}" in diskcheck | backup | erasurecheck) ;; *) return 0 ;; esac
  command -v journalctl >/dev/null 2>&1 || return 0
  # The failed run only: systemd hands an OnFailure= unit its id (MONITOR_INVOCATION_ID),
  # else the unit's current one. Without a valid id there is no reason: the unit's whole
  # history could give an older run's line.
  id="${MONITOR_INVOCATION_ID:-}"
  invocation_id "${id}" \
    || id="$(timeout 5 systemctl show -p InvocationID --value "${unit}" 2>/dev/null)" || id=""
  invocation_id "${id}" || return 0
  timeout "${JOURNAL_TIMEOUT}" journalctl --no-pager -q -o cat -p err \
    "_SYSTEMD_INVOCATION_ID=${id}" 2>/dev/null \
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
mkdir -p "${OP_ALERT_DIR}" 2>/dev/null
if (printf '%s\n' "${line}" >> "${MARKER}") 2>/dev/null; then
  echo "alert: recorded: ${line}" >&2
else
  echo "alert: could not write ${MARKER} (a full disk?): this alert is NOT on this host: ${line}" >&2
fi

if [ -z "${cmd}" ]; then
  echo "alert: ${NO_NOTIFIER}: this alert stays on this host" >&2
elif ! timeout 30 sh -c "${cmd}" alert "${line}"; then
  echo "alert: the notifier command failed" >&2
  (printf '%s\n' "$(stamp) alert.sh: the notifier command failed" >> "${MARKER}") 2>/dev/null
fi
exit 0

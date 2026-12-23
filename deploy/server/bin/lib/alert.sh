# shellcheck shell=bash
# Open Persona: the alert notifier's setting, and the failure line of a kit check (R9-380).
# Sourced, never run: by bin/alert.sh, bin/preflight.sh and the checks the alert unit
# watches (bin/backup.sh, bin/diskcheck.sh, bin/erasurecheck.sh).

# alert_cmd <alert.env>: prints the command OP_ALERT_CMD holds, read the way render_env.py
# writes it and Compose reads it: unquoted; '...' literally; "..." with \\, \" and \n
# unescaped and $$ read as $. Prints nothing when the file or the setting is missing or
# empty, '' and "" included: then there is no notifier.
alert_cmd() {
  local value
  [ -r "$1" ] || return 0
  value="$(sed -n 's/^OP_ALERT_CMD=//p' "$1" | tail -n 1)"
  value="${value%$'\r'}"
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

# check_failed <line>: a kit check's failure line, on stderr. Under systemd, where stderr is
# the journal stream named in JOURNAL_STREAM, it carries the error priority (<3>, which
# journald takes off): bin/alert.sh reads the failed run's error lines in the unit's own
# prefix as the alert's reason. On a terminal it is the plain line.
check_failed() {
  local level=""
  if [ -n "${JOURNAL_STREAM:-}" ] \
      && [ "$(stat -L -c '%d:%i' /dev/fd/3 3>&2 2>/dev/null)" = "${JOURNAL_STREAM}" ]; then
    level="<3>"
  fi
  printf '%s%s\n' "${level}" "$*" >&2
}

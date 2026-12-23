# shellcheck shell=bash
# Open Persona: the failure lines of a kit check (R9-380). Sourced, never run: by the
# checks the alert unit watches (bin/backup.sh, bin/diskcheck.sh, bin/erasurecheck.sh).
# bin/alert.sh itself needs nothing here: it reads OP_ALERT_CMD on its own.

# check_failed <line>: a kit check's failure line, on stderr. Under systemd, where stderr is
# the journal stream named in JOURNAL_STREAM, it carries the error priority (<3>, which
# journald takes off): bin/alert.sh reads the failed run's error lines in the unit's own
# prefix as the alert's reason. On a terminal it is the plain line.
check_said=0
check_failed() {
  local level=""
  if [ -n "${JOURNAL_STREAM:-}" ] \
      && [ "$(stat -L -c '%d:%i' /dev/fd/3 3>&2 2>/dev/null)" = "${JOURNAL_STREAM}" ]; then
    level="<3>"
  fi
  printf '%s%s\n' "${level}" "$*" >&2
  check_said=1
}

# check_exit <prefix>: a check's EXIT trap (trap 'check_exit backup' EXIT), so that every
# failure has a reason. On a non-zero exit with no check_failed line yet, it says which
# step was running, from check_step, which the check sets before each step in fixed words.
# Never the failed command or its output: either could hold a secret (OFFSITE_CMD holds a
# token). The exit status is kept.
check_step="the start"
check_exit() {
  local rc=$?
  if [ "${rc}" -ne 0 ] && [ "${check_said}" = 0 ]; then
    check_failed "$1: FAILED at ${check_step} (exit ${rc})"
  fi
  return "${rc}"
}

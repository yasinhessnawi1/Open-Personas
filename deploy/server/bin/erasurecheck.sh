#!/usr/bin/env bash
# Open Persona: erasure check (open-persona-erasurecheck.timer, hourly). Exits 1 when an
# erasure has failed or has been unfinished for 15 minutes or more, which raises an alert
# through the unit's OnFailure= (R9-284). The api resumes such erasures on its own; this is
# for the operator to look when that is not enough. Ids and counts only, never content.
# It also counts persona creates left unfinished for 30 minutes or more (R9-293): the api's
# sweep claims and erases one after 15, so one still there means that sweep is not running.
#
# And it counts the withdrawals from a purchase that wait for their refund at Stripe (R9-456):
# a new one within the hour, and every open one again once a day, at 07:00 UTC.
#
# With PERSONA_MEMORY_MANY_LANGUAGES=search it counts the memories that have waited an hour for
# their second vector (R9-504): the api fills them in within minutes, and until then their
# personas are searched in English, so one still there means the api cannot (its log says why).
#
# Each count is its own psql call, so one that fails never hides the other (R9-293 round 3).
# Before migration 069 has added personas.create_complete (a deploy between its build and its
# migrate), the abandoned-create count is skipped with a notice, not failed; the withdrawals
# are skipped the same way before 082. Each failure line goes through check_failed, so the last
# one is the alert's reason (R9-380). The withdrawals come last: a refund has a legal deadline.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=lib/alert.sh
. "${SCRIPT_DIR}/lib/alert.sh"
STALL_MINUTES="${OP_ERASURE_STALL_MINUTES:-15}"
CREATE_MINUTES="${OP_ABANDONED_CREATE_MINUTES:-30}"
case "${STALL_MINUTES}" in
  ''|*[!0-9]*) check_failed "erasurecheck: OP_ERASURE_STALL_MINUTES must be a whole number"; exit 2 ;;
esac
case "${CREATE_MINUTES}" in
  ''|*[!0-9]*) check_failed "erasurecheck: OP_ABANDONED_CREATE_MINUTES must be a whole number"; exit 2 ;;
esac

STALLED_SQL="SELECT count(*) FROM erasures WHERE state = 'failed' OR (state <> 'complete' AND requested_at < now() - interval '${STALL_MINUTES} minutes')"
COLUMN_SQL="SELECT count(*) FROM information_schema.columns WHERE table_schema = 'public' AND table_name = 'personas' AND column_name = 'create_complete'"
ABANDONED_SQL="SELECT count(*) FROM personas WHERE NOT create_complete AND created_at < now() - interval '${CREATE_MINUTES} minutes'"
WITHDRAWALS_TABLE_SQL="SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public' AND table_name = 'purchase_withdrawals'"
# 65 minutes, not 60: the timer may start a moment late, and telling twice is better than never.
DUE="> now() - interval '65 minutes' OR extract(hour FROM now() AT TIME ZONE 'UTC') = 7"
WITHDRAWALS_SQL="SELECT (SELECT count(*) FROM purchase_withdrawals WHERE refunded_at IS NULL AND (requested_at ${DUE})) + (SELECT count(*) FROM retained_billing_records WHERE reason = 'withdrawal_open' AND (occurred_at ${DUE}))"

# The end of embedding_wide_of is the hash of the text that vector was made from.
VECTORS_SQL="SELECT count(*) FROM memory_chunks WHERE superseded_by IS NULL AND created_at < now() - interval '60 minutes' AND (embedding_wide IS NULL OR embedding_wide_of IS NULL OR right(embedding_wide_of, length(content_hash)) <> content_hash)"
COMMON_ENV="${OP_ENV_DIR:-/opt/open-persona/env}/common.env"

# One count, as a whole number on stdout; any failure or other answer returns non-zero.
count() {
  local answer
  answer="$("${SCRIPT_DIR}/compose.sh" exec -T postgres psql -U persona -d persona -X -q -t -A -c "$1")" \
    || return 1
  case "${answer}" in
    ''|*[!0-9]*) return 1 ;;
  esac
  echo "${answer}"
}

status=0
quiet=1

if stalled="$(count "${STALLED_SQL}")"; then
  if [ "${stalled}" != "0" ]; then
    check_failed "erasurecheck: ${stalled} erasure(s) failed or unfinished for ${STALL_MINUTES}+ minutes; see RUNBOOK.md, Alerts"
    status=1
  fi
else
  check_failed "erasurecheck: could not count stalled erasures"
  status=1
fi

if column="$(count "${COLUMN_SQL}")"; then
  if [ "${column}" = "0" ]; then
    echo "erasurecheck: personas.create_complete is not migrated yet (069); abandoned persona creates not counted"
    quiet=0
  elif abandoned="$(count "${ABANDONED_SQL}")"; then
    if [ "${abandoned}" != "0" ]; then
      check_failed "erasurecheck: ${abandoned} persona create(s) unfinished for ${CREATE_MINUTES}+ minutes; see RUNBOOK.md, Alerts"
      status=1
    fi
  else
    check_failed "erasurecheck: could not count abandoned persona creates"
    status=1
  fi
else
  check_failed "erasurecheck: could not count abandoned persona creates"
  status=1
fi

if grep -qE "^PERSONA_MEMORY_MANY_LANGUAGES=[\"']?search[\"']?[[:space:]]*\$" "${COMMON_ENV}" 2> /dev/null; then
  if vectors="$(count "${VECTORS_SQL}")"; then
    if [ "${vectors}" != "0" ]; then
      check_failed "erasurecheck: ${vectors} memories wait for their many-language vector; see RUNBOOK.md, Finding memories in many languages"
      status=1
    fi
  else
    check_failed "erasurecheck: could not count memories without a many-language vector"
    status=1
  fi
fi

if table="$(count "${WITHDRAWALS_TABLE_SQL}")"; then
  if [ "${table}" = "0" ]; then
    echo "erasurecheck: purchase_withdrawals is not migrated yet (082); withdrawals not counted"
  elif withdrawals="$(count "${WITHDRAWALS_SQL}")"; then
    if [ "${withdrawals}" != "0" ]; then
      check_failed "erasurecheck: ${withdrawals} withdrawal(s) from a purchase wait for a refund at Stripe; see RUNBOOK.md, Withdrawals from a purchase"
      status=1
    fi
  else
    check_failed "erasurecheck: could not count withdrawals from a purchase"
    status=1
  fi
else
  check_failed "erasurecheck: could not count withdrawals from a purchase"
  status=1
fi

if [ "${status}" = 0 ] && [ "${quiet}" = 1 ]; then
  echo "erasurecheck: no stalled erasures and no abandoned persona creates"
fi
exit "${status}"

# PR #116 (R9-380), second review, at 620e437

**Verdict: merge.** F1 to F6 are fixed. Nothing below blocks.

## Findings

**L1, low. `bin/alert.sh:145`, `bin/lib/alert.sh` check_exit.** A unit killed by systemd (timeout or `systemctl kill`) gets "no reason in its journal". systemd sends SIGTERM to the whole group, and bash dies by the signal without running its EXIT trap. Real systemd 255, `TimeoutStartSec=3`, hanging pg_dump: `Result=timeout`, alert sent, no reason. Kit units have no timeout, so this is rare. `MONITOR_SERVICE_RESULT` could give a fixed-word reason.

**L2, low, tests. `bin/alert.sh:162`.** No test checks the marker line written when the notifier fails, and it was rewritten. Deleting it (M19) leaves 311 passing. It works by hand.

**L3, low, tests.** Removing the `^` anchor of the prefix grep (`alert.sh:135`, M18) or widening the id check (`:114`, M6) survives. Not exploitable today: `-p err` keeps it to check_failed lines.

## What I ran

- 311 passed (alerts, disk, dns, hosts, oracle, voice, runbook). shellcheck: 0 warnings.
- **Real systemd 255 as PID 1** in a namespace, the kit's alert unit pointed at a copy, fake docker and df. Backup failing at pg_dump sent `backup: FAILED at the database dump (exit 3)`; `hunter2` from the tool's output: 2 in the journal, 0 at err, 0 sent. Diskcheck full: `... is 95% full (limit 85%)`. REFUSED run then a pg_dumpall failure: second alert named only the roles dump. Good run: nothing sent. Old ExecStart form (F2): old text. Without MONITOR_INVOCATION_ID: the systemctl fallback gave the same reason.
- Traps: success: rc 0, no line; `exit 3` keeps 3; tar's exit 1 passes; a failing `( )` subshell does not run the trap; a failing last command alerts; SIGTERM to bash alone gives `FAILED ... (exit 143)`.
- alert.sh: no lib/alert.sh still sends with reason (F1); hanging systemctl: no reason after 5 s (F4); unwritable marker: `could not write`, still sent; `"..."  \r` value works (F6); no args, `--unit` empty or bad, failing notifier: one send each.
- deploy.sh's warning as `nobody` under `set -euo pipefail` (F5): missing or empty dir, empty, unreadable or dangling marker, dir without r or x: right text, exit 0.
- 20 mutations of my own: 16 killed, 3 survived (M6, M18, M19), 1 invalid (broke the script).

## Not verified

- `test_server_kit.py`: not collected (tiktoken download blocked).
- No real host, docker or provision.sh; cgroup v2 mounted by hand.

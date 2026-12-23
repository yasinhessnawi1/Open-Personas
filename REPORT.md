# PR #116 (R9-380), review round 1: fixes

Branch `fix/r9-380-host-alerts`, commit 620e437 (on top of 96a33c3). Still a draft.

## Findings

- **CI (RUNBOOK block):** this was already fixed by 96a33c3 (`# on the host, as deploy`), and `test_server_runbook.py` passes. The new install block uses `# on the host, as ubuntu`.
- **F1:** the parser is back inside alert.sh, so a missing or broken `bin/lib/alert.sh` changes nothing. preflight asks `alert.sh --configured`. Tested with the lib missing and with it broken.
- **F2:** the RUNBOOK and CHANGELOG say to re-run provision.sh, or to `install` the unit and run `daemon-reload`. preflight warns, in `--env-only` too, while the installed unit differs from the kit's (`cmp`). The old call form is tested.
- **F3:** backup.sh and diskcheck.sh have an EXIT trap: `<prefix>: FAILED at <check_step> (exit N)`, in fixed words. It never uses the command, the tool's output or OFFSITE_CMD. The exit code is kept, and `require_data_mount` is covered. diskcheck needed the trap: a failing `df` exits under pipefail with no line. erasurecheck already has a line for every failure, so it has no trap.
- **F4:** MONITOR_INVOCATION_ID, then InvocationID, each checked as 32 hex digits. With no valid id there is no reason.
- **F5:** deploy.sh says "exists but is not readable", or names the directory when the directory itself cannot be read.
- **F6:** alert.sh says `could not write` instead of `recorded:` and still notifies. Trailing blanks after a quoted value are dropped.

## Tests

29 new tests. backup.sh, diskcheck.sh and erasurecheck.sh run with a fake docker, df, mountpoint and off-site command, and stderr is the JOURNAL_STREAM. A script applied 18 mutations one at a time and restored each file afterwards: CR strip, `check_failed` replaced by echo in backup.sh and in erasurecheck.sh (two places), the allowlist, the old call form, the systemctl timeout, and each fix. All 18 made a test fail. A trap returning 0 changes nothing in bash, so I checked the real risk, a trap that calls `exit 0`, and it is caught.

```
test_server_kit_{alerts,disk,dns,hosts,oracle,voice}.py + test_server_runbook.py: 311 passed
ruff check / ruff format --check: pass;  check-no-em-dashes.sh: clean
shellcheck -S warning -x: the 4 findings already on the branch, none new
```

## Open doubts

- `test_server_kit.py` cannot be collected here because tiktoken's download is blocked. Its erasure tests still copy `lib/alert.sh`, which remains correct.
- There is still no live systemd. MONITOR_INVOCATION_ID needs systemd 251 or later (Ubuntu 24.04 has 255). If it is absent, systemctl is still asked.
- preflight does not warn when the alert unit is missing entirely, only when it differs.
- preflight_voice.sh and deploy_voice.sh still lack the new warnings. They were not in scope.

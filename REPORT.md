# Review of PR #116 (R9-380), commit 6768183

**Verdict: fix first.** F1 and F2 are small. F3 is strongly advised.

## Findings

**F1, medium. `bin/alert.sh:30`.** lib/alert.sh is sourced with no fallback. If the file is missing, `alert_cmd` is not found and `cmd` stays empty. The marker is written, but the notifier never runs, and line 102 wrongly says "no notifier is set". Ran: `sent: 0`, `marker: 1`. On main, alert.sh needed no lib. Fix: fall back to an inline parser.

**F2, medium. `systemd/open-persona-alert@.service:11`.** Only provision.sh installs units, so the production host keeps the old `ExecStart=alert.sh %i "..."`. That old form still records and notifies, but carries no reason. RUNBOOK (line 742) and CHANGELOG never say to reinstall the unit and run `daemon-reload`. On the host that caused this issue, the reason stays inert. Untested (M17 survives).

**F3, medium. `bin/backup.sh:32,53-64`.** Only REFUSED calls `check_failed`. A missing mount, or psql, pg_dump, docker, tar or OFFSITE_CMD failing under `set -e`, alerts with "no reason". Add an EXIT trap: on a non-zero exit with no earlier line, `check_failed "backup: FAILED (exit $rc)"`. Use fixed text, never `$BASH_COMMAND`, since OFFSITE_CMD may hold a SAS token.

**F4, low. `bin/alert.sh:74-76`.** If systemctl hangs or fails, the lookup falls back to `--unit=` over all history. Ran with a systemctl stub that hangs: after 5 s the alert carried an older `backup: REFUSED` line as the cause. Ubuntu 24.04 (systemd 255) gives OnFailure= units `MONITOR_INVOCATION_ID`: use it first, and give no reason on fallback.

**F5, low. `bin/deploy.sh:53`.** Stays silent if the marker cannot be read. Provision makes the directory `root:deploy 2770`, and umask 007 keeps files group-readable. It is unreadable only if alert.sh's own `mkdir -p` made the directory before provision ran (root:root). Say "exists but not readable".

**F6, low.** With a full disk, line 99 prints `recorded:` although the write failed. The notifier still ran (`sent: 1`). A trailing space after a quoted value breaks the notifier while preflight says "set". `--test` catches that.

**Points 6 and 7:** the voice host uses the full checkout, so lib/ is present (no image or file list). deploy_voice.sh and preflight_voice.sh lack the new warnings. The forwarded text is only kit text, paths, limits and counts checked to be numeric.

## What I ran
- `pytest test_server_kit_alerts.py test_server_kit_disk.py`: `58 passed`. `test_server_kit.py` could not be collected: the proxy blocks tiktoken's download.
- shellcheck at warning level: no new findings.
- render_env `quote()` round trip through `alert_cmd`, 307 values: all equal.
- `stat -L -c %d:%i` on a socket matched `os.fstat` (`9:53313`), the JOURNAL_STREAM format.
- 19 mutations. **Survived:** CR strip (M8); `check_failed` swapped for echo in backup.sh and erasurecheck.sh (M11, M15: those scripts never run in the tests); prefix allowlist removed (M12); old call form (M17); systemctl timeout removed (M18).

## Not verified
No real systemd here: PID 1 is not systemd, and `systemctl` reports `offline`. So these were not checked live: journald stripping `<3>`, `_SYSTEMD_INVOCATION_ID` on stream entries, and InvocationID when OnFailure= fires. Each matches systemd's documentation.

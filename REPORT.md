# R9-380 host alerts: implementation report

Branch `fix/r9-380-host-alerts`, draft PR #116 against main. Not merged, not marked ready.

## What was done

- `deploy.sh` warns (count plus the last 5 marker lines) about unacknowledged alerts, after preflight and again before `deployed`. It never refuses.
- `open-persona-alert@.service` runs `alert.sh --unit %i`. The reason is the failed run's last journal line at priority err that starts with that unit's own prefix (`diskcheck:`, `backup:`, `erasurecheck:`). It keeps printable ASCII only and is capped at 200 characters. The checks write failure lines through `check_failed` (new `bin/lib/alert.sh`), which adds `<3>` only when stderr is the journal stream. If journalctl is missing, empty or slow (10 s), the line says `no reason in its journal` and the alert is still recorded and sent.
- `OP_ALERT_CMD` is read unquoted, single-quoted or double-quoted, the way `render_env.py` writes it. `''` and `""` count as not set, and alert.sh logs that.
- `alert.sh --test` sends a line marked TEST and writes nothing to the marker. It exits 1 with a plain message when no notifier is set or the command fails.
- preflight (full run and `--env-only`) warns, never fails, when no notifier is set.
- Updated: the RUNBOOK Alerts section, alert.env.example and CHANGELOG.

## Tests

```
test_server_kit_alerts.py: 28 passed
test_server_kit*.py (--noconftest, placeholder chain_report): 353 passed, 3 failed
```

The 3 failures are ModuleNotFoundError: persona_api. The workspace could not be installed because the torch host is blocked, and none of those tests touch the changed files. 23 mutations (each behaviour removed in turn) were all caught by a failing test. shellcheck: no new findings. ruff and the dash check pass.

## Open doubts

- No live systemd. Not checked: that journald strips `<3>` and records the line at err, and that `InvocationID` still names the failed run when OnFailure fires. If either is wrong, the alert still goes out, without its reason. One forced failing diskcheck on the host would confirm it.
- A backup failing without a `backup:` line (pg_dump under set -e) alerts with no reason. A small ERR trap would fix that.
- `preflight_voice.sh` does not warn about the notifier yet.
- New tests import fixtures from `test_server_kit_disk.py`. No other test file in the repo does this yet.

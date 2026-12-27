"""R9-380: a failing backup or disk check reaches the owner, and says what is wrong.

In production seven nightly backups and seven disk checks failed in a row and nobody
noticed: OP_ALERT_CMD was empty, so every alert stayed in the marker on the host; deploy.sh
runs ``preflight.sh --env-only``, which never looked at the marker; and the alert line only
said which unit failed. Pinned here, against a local fake notifier (a command that appends
its argument to a file) and a fake ``journalctl`` and ``systemctl`` on PATH:

* alert.sh reads OP_ALERT_CMD unquoted, single-quoted or double-quoted, as render_env.py
  writes it; an empty quoted value is not a notifier;
* the alert line carries the failed unit's own last error line, on one line, without
  control characters, capped, and only a line in the kit's own prefix for that unit; the
  alert is recorded whatever happens to the journal;
* ``alert.sh --test`` proves delivery and leaves the marker alone;
* deploy.sh warns, at its start and at its end, about unacknowledged alerts;
* preflight warns, never fails, when no notifier is set;
* a kit check's failure line carries the journal's error priority under systemd.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from test_server_kit_disk import _deploy, _host

ROOT = Path(__file__).resolve().parents[2]
KIT = ROOT / "deploy" / "server"
ALERT = KIT / "bin" / "alert.sh"

# Every tool alert.sh may run, linked into a PATH of its own so a test can leave one out.
_TOOLS = (
    "bash", "sh", "date", "hostname", "mkdir", "mv", "printf", "sed", "tail", "head",
    "timeout", "tr", "grep", "cut", "cat", "sleep", "wc", "dirname",
)  # fmt: skip

# The fake journal: prints $STUB_DIR/journal and logs its arguments; `slow` makes it hang.
_JOURNALCTL = r"""#!/usr/bin/env bash
printf '%s\n' "$*" >> "${STUB_DIR}/journalctl_args"
[ -e "${STUB_DIR}/slow" ] && exec sleep 30
cat "${STUB_DIR}/journal" 2>/dev/null
exit 0
"""
# The fake systemctl: the failed unit's InvocationID, or $STUB_DIR/invocation_id when it
# exists; `systemctl_slow` makes it hang.
_SYSTEMCTL = r"""#!/usr/bin/env bash
[ -e "${STUB_DIR}/systemctl_slow" ] && exec sleep 30
if [ "$*" = "show -p InvocationID --value $5" ]; then
  if [ -e "${STUB_DIR}/invocation_id" ]; then
    cat "${STUB_DIR}/invocation_id"
  else
    echo 0123456789abcdef0123456789abcdef
  fi
fi
exit 0
"""


def _bash() -> str:
    bash = shutil.which("bash")
    if bash is None:
        pytest.skip("bash unavailable")
    return bash


def _render_env() -> object:
    spec = importlib.util.spec_from_file_location("render_env_r9_380", KIT / "render_env.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class Host:
    """A fake host for alert.sh: env dir, alert dir, stub dir and a PATH of linked tools."""

    def __init__(self, tmp_path: Path, *, journal: bool = True) -> None:
        self.env_dir = tmp_path / "env"
        self.alert_dir = tmp_path / "alerts"
        self.stubs = tmp_path / "stubs"
        self.state = tmp_path / "state"
        self.sent = tmp_path / "sent"
        for path in (self.env_dir, self.stubs, self.state):
            path.mkdir()
        for tool in _TOOLS:
            found = shutil.which(tool)
            assert found is not None, tool
            (self.stubs / tool).symlink_to(found)
        if journal:
            for name, body in (("journalctl", _JOURNALCTL), ("systemctl", _SYSTEMCTL)):
                (self.stubs / name).write_text(body, encoding="utf-8")
                (self.stubs / name).chmod(0o755)

    @property
    def notifier(self) -> str:
        """The fake notifier: appends the alert line to the file `sent`."""
        return f"printf '%s\\n' \"$1\" >> {self.sent}"

    def alert_env(self, line: str) -> None:
        (self.env_dir / "alert.env").write_text(line + "\n", encoding="utf-8")

    def journal(self, text: str) -> None:
        (self.state / "journal").write_text(text, encoding="utf-8")

    def run(
        self, *args: str, script: Path = ALERT, **extra: str
    ) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.stubs),
            "STUB_DIR": str(self.state),
            "OP_ENV_DIR": str(self.env_dir),
            "OP_ALERT_DIR": str(self.alert_dir),
            **extra,
        }
        return subprocess.run(
            [_bash(), str(script), *args],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=20,
        )

    def marker(self) -> list[str]:
        path = self.alert_dir / "ALERTS"
        return path.read_text(encoding="utf-8").splitlines() if path.exists() else []

    def delivered(self) -> list[str]:
        return self.sent.read_text(encoding="utf-8").splitlines() if self.sent.exists() else []


# --- OP_ALERT_CMD, however it is quoted ------------------------------------------------


@pytest.mark.parametrize("form", ["unquoted", "single", "double", "rendered"])
def test_the_notifier_runs_however_its_value_is_quoted(tmp_path: Path, form: str) -> None:
    host = Host(tmp_path)
    cmd = host.notifier
    if form == "unquoted":
        host.alert_env(f"OP_ALERT_CMD={cmd}")
    elif form == "single":
        host.alert_env(f"OP_ALERT_CMD='{cmd.replace(chr(39), chr(34))}'")
    elif form == "double":
        escaped = cmd.replace("\\", "\\\\").replace('"', '\\"')
        host.alert_env(f'OP_ALERT_CMD="{escaped}"')
    else:
        # render_env.py writes a value holding a single quote double-quoted, $ as $$.
        rendered = _render_env().quote(cmd)  # type: ignore[attr-defined]
        assert rendered.startswith('"'), rendered
        host.alert_env(f"OP_ALERT_CMD={rendered}")
    result = host.run("backup", "a test message")
    assert result.returncode == 0, result.stderr
    delivered = host.delivered()
    assert len(delivered) == 1, (result.stderr, host.marker())
    assert delivered[0].endswith("backup: a test message")
    assert "notifier command failed" not in "\n".join(host.marker())


@pytest.mark.parametrize("value", ["", "''", '""'])
def test_an_empty_value_is_no_notifier_and_says_so(tmp_path: Path, value: str) -> None:
    host = Host(tmp_path)
    host.alert_env(f"OP_ALERT_CMD={value}")
    result = host.run("backup", "a test message")
    assert result.returncode == 0
    assert len(host.marker()) == 1, "the alert is recorded"
    assert "notifier command failed" not in "\n".join(host.marker())
    assert "no notifier is set" in result.stderr


def test_a_failing_notifier_is_recorded_in_the_marker(tmp_path: Path) -> None:
    """R9-387: an alert that never left the host says so where the operator looks."""
    host = Host(tmp_path)
    host.alert_env("OP_ALERT_CMD='exit 7'")
    result = host.run("backup", "a test message")
    assert result.returncode == 0, result.stderr
    marker = host.marker()
    assert len(marker) == 2, marker
    assert marker[0].endswith("backup: a test message"), "the alert itself comes first"
    assert marker[1].endswith("alert.sh: the notifier command failed")
    assert "the notifier command failed" in result.stderr


# --- the reason, from the failed unit's journal -----------------------------------------


def test_the_alert_line_carries_the_units_own_error_line(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.alert_env(f"OP_ALERT_CMD='{host.notifier.replace(chr(39), chr(34))}'")
    host.journal(
        "diskcheck: /srv/open-persona/backups is 97% full (limit 85%)\n"
        "DATABASE_URL=postgresql+psycopg://persona:hunter2@postgres:5432/persona\n"
        "backup: REFUSED: 3 GB free under /srv/open-persona/backups, need 20 GB\n"
        "diskcheck: / is 91% full (limit 85%)\n"
        "Traceback: user said something private\n"
    )
    result = host.run("--unit", "open-persona-diskcheck.service")
    assert result.returncode == 0, result.stderr
    marker = host.marker()
    assert len(marker) == 1
    line = marker[0]
    assert "open-persona-diskcheck.service" in line
    assert "diskcheck: / is 91% full (limit 85%)" in line, "the last error line of the unit"
    assert "hunter2" not in line, "only the kit's own lines"
    assert "private" not in line, "only the kit's own lines"
    assert "REFUSED" not in line, "only the failed unit's own prefix"
    assert host.delivered() == marker, "the notifier gets the same line"
    args = (host.state / "journalctl_args").read_text(encoding="utf-8")
    assert "_SYSTEMD_INVOCATION_ID=0123456789abcdef0123456789abcdef" in args, "that run only"
    assert "-p err" in args, "error lines only"


def test_a_line_that_only_contains_the_prefix_is_no_reason(tmp_path: Path) -> None:
    """R9-387: the prefix starts the line. Another tool's line may quote it, and hold more."""
    host = Host(tmp_path)
    host.journal("psql: password=hunter2 while running diskcheck: / is 91% full\n")
    host.run("--unit", "open-persona-diskcheck.service")
    marker = host.marker()
    assert len(marker) == 1
    assert "hunter2" not in marker[0]
    assert "no reason in its journal" in marker[0]


def test_the_backups_refused_line_is_the_reason(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.journal("backup: REFUSED: 3 GB free under /srv/open-persona/backups, need 20 GB\n")
    host.run("--unit", "open-persona-backup.service")
    assert "backup: REFUSED: 3 GB free" in host.marker()[0]


def test_the_reason_loses_control_characters_and_is_capped(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.journal("diskcheck: \x1b[31m/srv\x07 is 99% full\r " + "x" * 2000 + "\n")
    host.run("--unit", "open-persona-diskcheck.service")
    marker = host.marker()
    assert len(marker) == 1, "one line"
    line = marker[0]
    for control in ("\x1b", "\x07", "\r"):
        assert control not in line
    assert "diskcheck: [31m/srv is 99% full" in line
    assert len(line) < 500, len(line)


@pytest.mark.parametrize("journal", ["missing", "empty", "slow", "foreign lines only"])
def test_an_alert_is_never_lost_to_the_journal(tmp_path: Path, journal: str) -> None:
    host = Host(tmp_path, journal=journal != "missing")
    host.alert_env(f"OP_ALERT_CMD='{host.notifier.replace(chr(39), chr(34))}'")
    if journal == "slow":
        (host.state / "slow").touch()
        host.journal("diskcheck: / is 91% full (limit 85%)\n")
    elif journal == "foreign lines only":
        host.journal("Some secret=abc\nbackup: REFUSED: 1 GB free\n")
    result = host.run("--unit", "open-persona-diskcheck.service", OP_ALERT_JOURNAL_TIMEOUT="1")
    assert result.returncode == 0, result.stderr
    marker = host.marker()
    assert len(marker) == 1
    assert "open-persona-diskcheck.service failed" in marker[0]
    assert "journalctl -u open-persona-diskcheck.service" in marker[0]
    assert "secret" not in marker[0]
    assert "REFUSED" not in marker[0]
    assert host.delivered() == marker


def test_a_strange_unit_name_is_not_passed_on(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.journal("diskcheck: / is 91% full (limit 85%)\n")
    result = host.run("--unit", "x; touch pwned\n2026-01-01T00:00:00Z forged: line")
    assert result.returncode == 0
    assert len(host.marker()) == 1, "a newline in the name cannot forge a marker line"
    assert "forged" not in host.marker()[0]
    assert not (host.state / "journalctl_args").exists(), "the journal is not asked"


def test_the_alert_unit_hands_alert_sh_the_unit() -> None:
    unit = (KIT / "systemd" / "open-persona-alert@.service").read_text(encoding="utf-8")
    assert "bin/alert.sh --unit %i\n" in unit


# --- alert.sh --test ------------------------------------------------------------------


def test_a_test_alert_is_delivered_and_not_recorded(tmp_path: Path) -> None:
    host = Host(tmp_path)
    host.alert_env(f"OP_ALERT_CMD='{host.notifier.replace(chr(39), chr(34))}'")
    result = host.run("--test")
    assert result.returncode == 0, result.stderr
    delivered = host.delivered()
    assert len(delivered) == 1
    assert "TEST" in delivered[0]
    assert host.marker() == [], "a test is not an alert"
    assert "sent" in result.stdout


@pytest.mark.parametrize("setting", ["OP_ALERT_CMD=", "OP_ALERT_CMD='exit 3'", None])
def test_a_test_alert_fails_plainly(tmp_path: Path, setting: str | None) -> None:
    host = Host(tmp_path)
    if setting is not None:
        host.alert_env(setting)
    result = host.run("--test")
    assert result.returncode != 0
    assert host.marker() == []
    expected = "failed" if setting and "exit" in setting else "no notifier is set"
    assert expected in result.stderr


# --- deploy.sh and preflight ------------------------------------------------------------


def test_a_deploy_warns_about_unacknowledged_alerts_at_start_and_end(tmp_path: Path) -> None:
    host = _host(tmp_path)
    alerts = tmp_path / "alerts"
    alerts.mkdir()
    (alerts / "ALERTS").write_text(
        "".join(f"2026-12-1{i}T03:30:00Z core diskcheck: / is 9{i}% full\n" for i in range(7)),
        encoding="utf-8",
    )
    result, _ = _deploy(host, OP_ALERT_DIR=str(alerts))
    assert result.returncode == 0, "it warns, it does not refuse"
    err = result.stderr
    assert err.count("WARNING: 7 unacknowledged alert(s)") == 2, err
    assert "diskcheck: / is 96% full" in err, "the last lines of the marker"
    first = err.index("WARNING: 7 unacknowledged")
    assert first < err.index("deploy: building"), "at the start"
    assert err.rindex("WARNING: 7 unacknowledged") > err.index("deploy: starting"), "at the end"


def test_a_deploy_without_alerts_says_nothing_of_them(tmp_path: Path) -> None:
    host = _host(tmp_path)
    result, _ = _deploy(host, OP_ALERT_DIR=str(tmp_path / "alerts"))
    assert result.returncode == 0, result.stderr
    assert "unacknowledged" not in result.stderr


_ENV_FILES = {
    "common": "",
    "api": (
        "DATABASE_URL='postgresql+psycopg://persona_platform:x@postgres:5432/persona'\n"
        "APP_DATABASE_URL='postgresql+psycopg://persona_app:x@postgres:5432/persona'\n"
    ),
    "postgres": "",
    "migrate": "DATABASE_URL='postgresql+psycopg://persona:x@postgres:5432/persona'\n",
    "caddy": "",
}


@pytest.mark.parametrize("value", ["", "''", '""', "'curl -fsS -d \"$1\" localhost'"])
def test_preflight_warns_and_does_not_fail_without_a_notifier(tmp_path: Path, value: str) -> None:
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    for name, text in {**_ENV_FILES, "alert": f"OP_ALERT_CMD={value}\n"}.items():
        (env_dir / f"{name}.env").write_text(text, encoding="utf-8")
        (env_dir / f"{name}.env").chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith("OP_")}
    env.update({"OP_ENV_DIR": str(env_dir), "OP_HOST_PROFILE": "oracle", "OP_VOICELINK": "0"})
    result = subprocess.run(
        [_bash(), str(KIT / "bin" / "preflight.sh"), "--env-only"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    warned = "no notifier is set" in result.stderr
    assert warned == ("curl" not in value), result.stderr


# --- the error priority of a check's failure line ---------------------------------------


@pytest.mark.parametrize("under_systemd", [True, False])
def test_a_full_disk_line_carries_the_error_priority_under_systemd(
    tmp_path: Path, under_systemd: bool
) -> None:
    host = _host(tmp_path)
    (host["state"] / "pcent").write_text("91\n", encoding="utf-8")
    err_path = tmp_path / "stderr"
    env = {key: value for key, value in os.environ.items() if not key.startswith("OP_")}
    env.pop("JOURNAL_STREAM", None)
    env.update(
        {
            "PATH": f"{host['stubs']}:{os.environ['PATH']}",
            "STUB_DIR": str(host["state"]),
            "OP_DATA_DIR": str(host["data_dir"]),
            "OP_CONTAINERD_CONFIG": str(host["config"]),
        }
    )
    with err_path.open("w") as err:
        if under_systemd:
            st = os.fstat(err.fileno())
            env["JOURNAL_STREAM"] = f"{st.st_dev}:{st.st_ino}"
        result = subprocess.run(
            [_bash(), str(host["kit"] / "bin" / "diskcheck.sh")],
            stdout=subprocess.PIPE,
            stderr=err,
            text=True,
            check=False,
            env=env,
            timeout=60,
        )
    assert result.returncode == 1
    lines = err_path.read_text(encoding="utf-8").splitlines()
    assert lines, "a line for each full filesystem"
    for line in lines:
        assert line.startswith("<3>diskcheck: " if under_systemd else "diskcheck: "), line
    assert "<3>" not in result.stdout, "an ok line keeps the default priority"


# --- review round 1 (R9-380) -------------------------------------------------------------


def _sent_by(host: Host) -> None:
    host.alert_env(f"OP_ALERT_CMD='{host.notifier.replace(chr(39), chr(34))}'")


@pytest.mark.parametrize("lib", ["missing", "broken"])
def test_alert_sh_sends_through_the_notifier_without_its_lib(tmp_path: Path, lib: str) -> None:
    # F1: on main alert.sh needed no lib; a missing or broken lib/alert.sh must not turn
    # a set notifier into "no notifier is set".
    host = Host(tmp_path)
    _sent_by(host)
    alone = tmp_path / "kit" / "bin"
    alone.mkdir(parents=True)
    shutil.copy(ALERT, alone / "alert.sh")
    if lib == "broken":
        (alone / "lib").mkdir()
        (alone / "lib" / "alert.sh").write_text("alert_cmd() { :; }\nexit 3\n", encoding="utf-8")
    result = host.run("backup", "a test message", script=alone / "alert.sh")
    assert result.returncode == 0, result.stderr
    assert len(host.marker()) == 1, "the marker is always written"
    assert len(host.delivered()) == 1, result.stderr
    assert "no notifier is set" not in result.stderr


def test_the_old_call_form_of_an_installed_unit_still_records_and_sends(tmp_path: Path) -> None:
    # F2: a host whose alert unit predates --unit calls `alert.sh <unit> "<message>"`.
    host = Host(tmp_path)
    _sent_by(host)
    unit = "open-persona-backup.service"
    message = f"systemd unit {unit} failed; see: journalctl -u {unit}"
    result = host.run(unit, message)
    assert result.returncode == 0, result.stderr
    marker = host.marker()
    assert len(marker) == 1
    assert marker[0].endswith(f"{unit}: {message}")
    assert host.delivered() == marker


@pytest.mark.parametrize("unit", ["old", "current", "absent"])
def test_preflight_warns_when_the_installed_alert_unit_is_not_the_kits(
    tmp_path: Path, unit: str
) -> None:
    # F2: only provision.sh installs units, so a deploy must show a stale alert unit.
    systemd = tmp_path / "systemd"
    systemd.mkdir()
    kit_unit = KIT / "systemd" / "open-persona-alert@.service"
    if unit == "old":
        text = kit_unit.read_text(encoding="utf-8").replace(
            "alert.sh --unit %i", 'alert.sh %i "systemd unit %i failed; see: journalctl -u %i"'
        )
        (systemd / kit_unit.name).write_text(text, encoding="utf-8")
    elif unit == "current":
        shutil.copy(kit_unit, systemd / kit_unit.name)
    result = _preflight(tmp_path, "''", OP_SYSTEMD_DIR=str(systemd))
    assert result.returncode == 0, result.stdout + result.stderr
    warned = "open-persona-alert@.service differs from the kit's" in result.stderr
    assert warned == (unit == "old"), result.stderr
    if warned:
        assert "daemon-reload" in result.stderr


def test_the_journal_lookup_prefers_monitor_invocation_id(tmp_path: Path) -> None:
    # F4: systemd hands an OnFailure= unit the failed run's id; it beats systemctl's.
    host = Host(tmp_path)
    host.journal("diskcheck: / is 91% full (limit 85%)\n")
    monitor = "fedcba9876543210fedcba9876543210"
    host.run("--unit", "open-persona-diskcheck.service", MONITOR_INVOCATION_ID=monitor)
    args = (host.state / "journalctl_args").read_text(encoding="utf-8")
    assert f"_SYSTEMD_INVOCATION_ID={monitor}" in args
    assert "0123456789abcdef" not in args


# R9-387: each is wrong in one way only, so the length and the alphabet are both checked.
_BAD_IDS = {
    "too short": "0123456789abcdef0123456789abcde",
    "too long": "0123456789abcdef0123456789abcdef0",
    "not hex": "0123456789abcdef0123456789abcdeg",
    "upper case": "0123456789ABCDEF0123456789ABCDEF",
    "a second match": "0123456789abcdef _TRANSPORT=krnl",
}


@pytest.mark.parametrize("bad", _BAD_IDS.values(), ids=_BAD_IDS.keys())
def test_an_id_that_is_not_one_never_reaches_the_journal(tmp_path: Path, bad: str) -> None:
    host = Host(tmp_path)
    host.journal("diskcheck: / is 91% full (limit 85%)\n")
    host.run("--unit", "open-persona-diskcheck.service", MONITOR_INVOCATION_ID=bad)
    args = (host.state / "journalctl_args").read_text(encoding="utf-8")
    assert "_SYSTEMD_INVOCATION_ID=0123456789abcdef0123456789abcdef\n" in args, "systemctl's id"
    assert "91% full" in host.marker()[0]

    (host.state / "journalctl_args").unlink()
    (host.state / "invocation_id").write_text(bad + "\n", encoding="utf-8")
    host.run("--unit", "open-persona-diskcheck.service", MONITOR_INVOCATION_ID=bad)
    assert not (host.state / "journalctl_args").exists(), "no id: the journal is not asked"
    assert "no reason in its journal" in host.marker()[1]


@pytest.mark.parametrize("systemctl", ["hangs", "no id", "not an id"])
def test_without_the_runs_id_the_alert_carries_no_older_reason(
    tmp_path: Path, systemctl: str
) -> None:
    # F4: falling back to the unit's whole history once sent an older run's line.
    host = Host(tmp_path)
    _sent_by(host)
    host.journal("backup: REFUSED: 3 GB free under /srv/open-persona/backups, need 20 GB\n")
    if systemctl == "hangs":
        (host.state / "systemctl_slow").touch()
    else:
        id_text = "" if systemctl == "no id" else "0123456789abcdef; rm -rf /\n"
        (host.state / "invocation_id").write_text(id_text, encoding="utf-8")
    result = host.run(
        "--unit", "open-persona-backup.service", MONITOR_INVOCATION_ID="not-a-valid-id"
    )
    assert result.returncode == 0, result.stderr
    marker = host.marker()
    assert len(marker) == 1
    assert "REFUSED" not in marker[0]
    assert "no reason in its journal" in marker[0]
    assert not (host.state / "journalctl_args").exists(), "the journal is not asked"
    assert host.delivered() == marker


def test_only_the_kits_check_units_have_a_reason_read(tmp_path: Path) -> None:
    # The prefix allowlist: another unit's own lines are never forwarded.
    host = Host(tmp_path)
    host.journal("api: DATABASE_URL=postgresql://persona:hunter2@postgres/persona\n")
    result = host.run("--unit", "open-persona-api.service")
    assert result.returncode == 0, result.stderr
    assert "hunter2" not in host.marker()[0]
    assert not (host.state / "journalctl_args").exists(), "the journal is not asked"


@pytest.mark.parametrize("ending", ["\r", "   ", " \t", "  \r"])
def test_a_quoted_value_with_a_windows_or_blank_ending_is_still_the_notifier(
    tmp_path: Path, ending: str
) -> None:
    # CR strip, and F6: a trailing space after the quote broke the notifier.
    host = Host(tmp_path)
    cmd = host.notifier.replace(chr(39), chr(34))
    (host.env_dir / "alert.env").write_bytes(f"OP_ALERT_CMD='{cmd}'{ending}\n".encode())
    result = host.run("backup", "a test message")
    assert len(host.delivered()) == 1, result.stderr
    assert "no notifier is set" not in result.stderr


def test_an_unwritable_marker_is_said_and_the_alert_still_sent(tmp_path: Path) -> None:
    # F6: `recorded:` was printed when the write had failed (a full disk).
    host = Host(tmp_path)
    _sent_by(host)
    blocker = tmp_path / "not-a-directory"
    blocker.write_text("", encoding="utf-8")
    result = host.run("backup", "a test message", OP_ALERT_DIR=str(blocker / "alerts"))
    assert result.returncode == 0, result.stderr
    assert "recorded:" not in result.stderr
    assert "could not write" in result.stderr
    assert len(host.delivered()) == 1


def _deploy_warn_alerts() -> str:
    text = (KIT / "bin" / "deploy.sh").read_text(encoding="utf-8")
    start = text.index("warn_alerts() {")
    return text[start : text.index("\n}\n", start) + 3]


@pytest.mark.parametrize("hidden", ["marker", "directory"])
def test_a_deploy_says_when_the_marker_cannot_be_read(hidden: str) -> None:
    # F5: deploy stayed silent when it could not read the marker. The modes deny even the
    # owner (CI runs as the files' owner), and as root, which reads everything, the check
    # runs as nobody.
    base = Path(tempfile.mkdtemp(prefix="r9-380-"))
    try:
        base.chmod(0o755)
        alerts = base / "alerts"
        alerts.mkdir()
        (alerts / "ALERTS").write_text("2026-12-17T03:30:00Z core backup: x\n", encoding="utf-8")
        if hidden == "marker":
            alerts.chmod(0o755)
            (alerts / "ALERTS").chmod(0o000)
        else:
            alerts.chmod(0o600)
        script = (
            'say() { echo "deploy: $*" >&2; }\n'
            f"OP_ALERT_DIR={alerts}\n{_deploy_warn_alerts()}warn_alerts\n"
        )
        cmd = [_bash(), "-c", script]
        if os.geteuid() == 0:
            setpriv = shutil.which("setpriv")
            if setpriv is None:
                pytest.skip("running as root without setpriv")
            cmd = [setpriv, "--reuid=65534", "--regid=65534", "--clear-groups", *cmd]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
        assert result.returncode == 0, result.stderr
        assert "not readable" in result.stderr, result.stderr
        if hidden == "marker":
            assert "exists but is not readable" in result.stderr
    finally:
        for path in (base / "alerts", base / "alerts" / "ALERTS"):
            if path.exists():
                path.chmod(0o700)
        shutil.rmtree(base)


def _preflight(tmp_path: Path, value: str, **extra: str) -> subprocess.CompletedProcess[str]:
    env_dir = tmp_path / "env"
    env_dir.mkdir()
    for name, text in {**_ENV_FILES, "alert": f"OP_ALERT_CMD={value}\n"}.items():
        (env_dir / f"{name}.env").write_text(text, encoding="utf-8")
        (env_dir / f"{name}.env").chmod(0o600)
    env = {k: v for k, v in os.environ.items() if not k.startswith("OP_")}
    env.update({"OP_ENV_DIR": str(env_dir), "OP_HOST_PROFILE": "oracle", "OP_VOICELINK": "0"})
    env.setdefault("OP_SYSTEMD_DIR", str(tmp_path / "no-systemd"))
    env.update(extra)
    return subprocess.run(
        [_bash(), str(KIT / "bin" / "preflight.sh"), "--env-only"],
        capture_output=True,
        text=True,
        check=False,
        env=env,
        timeout=60,
    )


# --- the checks themselves, run with fake tools (backup.sh, erasurecheck.sh, diskcheck) --

# docker: `compose ... exec -T postgres <tool>` fails with 3 when $STUB_DIR/fail_<tool>
# exists, and then prints a line no alert may carry.
_DOCKER = r"""#!/usr/bin/env bash
for a in "$@"; do
  if [ -e "${STUB_DIR}/fail_${a}" ]; then
    echo "${a}: password=hunter2 in the tool's own output" >&2
    exit 3
  fi
done
case "$*" in *pg_dump\ *) echo dump ;; esac
exit 0
"""
_DF = r"""#!/usr/bin/env bash
[ -e "${STUB_DIR}/df_fails" ] && exit 2
case "$*" in
  *pcent*) echo Use%; echo "$(cat "${STUB_DIR}/pcent")%" ;;
  *) echo Avail; echo "$(cat "${STUB_DIR}/avail")G" ;;
esac
"""
_MOUNTPOINT = "#!/usr/bin/env bash\nexit 1\n"
_OFFSITE = "#!/usr/bin/env bash\nexit 4\n"


class Check:
    """A kit check run as systemd runs it: stderr is the journal stream in JOURNAL_STREAM."""

    def __init__(self, tmp_path: Path) -> None:
        self.tmp = tmp_path
        self.stubs = tmp_path / "check-stubs"
        self.state = tmp_path / "check-state"
        self.data = tmp_path / "data"
        for path in (self.stubs, self.state, self.data / "persona"):
            path.mkdir(parents=True)
        for name, body in (
            ("docker", _DOCKER),
            ("df", _DF),
            ("mountpoint", _MOUNTPOINT),
            ("offsite", _OFFSITE),
        ):
            (self.stubs / name).write_text(body, encoding="utf-8")
            (self.stubs / name).chmod(0o755)
        (self.state / "avail").write_text("40\n", encoding="utf-8")
        (self.state / "pcent").write_text("50\n", encoding="utf-8")

    def fail(self, name: str) -> None:
        (self.state / name).touch()

    def run(self, script: Path, **extra: str) -> tuple[int, list[str], str]:
        env = {key: value for key, value in os.environ.items() if not key.startswith("OP_")}
        env.pop("JOURNAL_STREAM", None)
        env.update(
            {
                "PATH": f"{self.stubs}:{os.environ['PATH']}",
                "STUB_DIR": str(self.state),
                "OP_HOST_PROFILE": "oracle",
                "OP_DATA_MOUNT": "",
                "OP_VOICELINK": "0",
                "OP_ENV_DIR": str(self.tmp / "env"),
                "OP_DATA_DIR": str(self.data),
                "OP_BACKUP_MIN_FREE_GB": "20",
                "OP_CONTAINERD_CONFIG": str(self.tmp / "no-containerd.toml"),
                "OFFSITE_CMD": "",
                **extra,
            }
        )
        err_path = self.tmp / "stderr"
        with err_path.open("w") as err:
            st = os.fstat(err.fileno())
            env["JOURNAL_STREAM"] = f"{st.st_dev}:{st.st_ino}"
            result = subprocess.run(
                [_bash(), str(script)],
                stdout=subprocess.PIPE,
                stderr=err,
                text=True,
                check=False,
                env=env,
                timeout=60,
            )
        stderr = err_path.read_text(encoding="utf-8")
        errors = [line for line in stderr.splitlines() if line.startswith("<3>")]
        return result.returncode, errors, stderr


BACKUP = KIT / "bin" / "backup.sh"


def test_a_refused_backup_says_why_at_the_error_priority(tmp_path: Path) -> None:
    check = Check(tmp_path)
    (check.state / "avail").write_text("3\n", encoding="utf-8")
    code, errors, stderr = check.run(BACKUP)
    assert code == 1, stderr
    assert errors == [f"<3>backup: REFUSED: 3 GB free under {check.data}/backups, need 20 GB"], (
        stderr
    )


@pytest.mark.parametrize(
    ("tool", "step"),
    [
        ("fail_psql", "the schema facts"),
        ("fail_pg_dump", "the database dump"),
        ("fail_pg_dumpall", "the roles dump"),
        ("fail_pg_restore", "the dump check"),
    ],
)
def test_a_backup_step_that_fails_is_named_and_keeps_its_exit_code(
    tmp_path: Path, tool: str, step: str
) -> None:
    # F3: a failure under set -e once alerted with "no reason".
    check = Check(tmp_path)
    check.fail(tool)
    code, errors, stderr = check.run(BACKUP)
    assert code == 3, stderr
    assert errors == [f"<3>backup: FAILED at {step} (exit 3)"], stderr
    assert "hunter2" not in "".join(errors), "never the tool's output"


def test_a_backup_without_its_block_volume_says_so(tmp_path: Path) -> None:
    check = Check(tmp_path)
    code, errors, stderr = check.run(BACKUP, OP_DATA_MOUNT=str(tmp_path / "srv"))
    assert code == 1, stderr
    assert errors == ["<3>backup: FAILED at the data mount check (exit 1)"], stderr


def test_a_failed_offsite_copy_never_carries_its_command(tmp_path: Path) -> None:
    check = Check(tmp_path)
    code, errors, stderr = check.run(BACKUP, OFFSITE_CMD="offsite --sas sig=SECRETTOKEN")
    assert code == 4, stderr
    assert errors == ["<3>backup: FAILED at the off-site copy (exit 4)"], stderr


def test_a_good_backup_has_no_error_line(tmp_path: Path) -> None:
    check = Check(tmp_path)
    code, errors, stderr = check.run(BACKUP)
    assert code == 0, stderr
    assert errors == [], stderr


def test_a_disk_check_that_cannot_read_the_usage_says_so(tmp_path: Path) -> None:
    check = Check(tmp_path)
    check.fail("df_fails")
    code, errors, stderr = check.run(KIT / "bin" / "diskcheck.sh")
    assert code == 2, stderr
    assert errors == ["<3>diskcheck: FAILED at reading the disk usage (exit 2)"], stderr


_ERASURE_COMPOSE = "#!/usr/bin/env bash\necho 'psql: could not connect' >&2\nexit 2\n"


@pytest.mark.parametrize("case", ["no database", "a bad setting"])
def test_an_erasure_check_failure_line_carries_the_error_priority(
    tmp_path: Path, case: str
) -> None:
    check = Check(tmp_path)
    bin_dir = tmp_path / "kit" / "bin"
    (bin_dir / "lib").mkdir(parents=True)
    shutil.copy(KIT / "bin" / "erasurecheck.sh", bin_dir / "erasurecheck.sh")
    shutil.copy(KIT / "bin" / "lib" / "alert.sh", bin_dir / "lib" / "alert.sh")
    (bin_dir / "compose.sh").write_text(_ERASURE_COMPOSE, encoding="utf-8")
    (bin_dir / "compose.sh").chmod(0o755)
    extra = {"OP_ERASURE_STALL_MINUTES": "soon"} if case == "a bad setting" else {}
    code, errors, stderr = check.run(bin_dir / "erasurecheck.sh", **extra)
    if case == "a bad setting":
        assert code == 2, stderr
        assert errors == ["<3>erasurecheck: OP_ERASURE_STALL_MINUTES must be a whole number"], (
            stderr
        )
    else:
        assert code == 1, stderr
        assert errors == [
            "<3>erasurecheck: could not count stalled erasures",
            "<3>erasurecheck: could not count abandoned persona creates",
            "<3>erasurecheck: could not count withdrawals from a purchase",
        ], stderr

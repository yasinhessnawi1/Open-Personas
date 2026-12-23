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
_SYSTEMCTL = r"""#!/usr/bin/env bash
[ "$*" = "show -p InvocationID --value $5" ] && echo 0123456789abcdef0123456789abcdef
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

    def run(self, *args: str, **extra: str) -> subprocess.CompletedProcess[str]:
        env = {
            "PATH": str(self.stubs),
            "STUB_DIR": str(self.state),
            "OP_ENV_DIR": str(self.env_dir),
            "OP_ALERT_DIR": str(self.alert_dir),
            **extra,
        }
        return subprocess.run(
            [_bash(), str(ALERT), *args],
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

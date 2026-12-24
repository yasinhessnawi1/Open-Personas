"""bin/alert_discord.py: a server alert as a Discord direct message (R9-380).

Pinned here: the message reaches the right person and pings nobody, the token is never
printed, and every failure exits non-zero, because alert.sh records a failed notifier
only when its command fails.
"""

from __future__ import annotations

import http.client
import http.server
import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from types import ModuleType

KIT = Path(__file__).resolve().parents[2] / "deploy" / "server"
USER = "123456789012345678"
LINE = "2026-12-24T03:00:00Z host diskcheck: / is 91% full (limit 85%)"
TOKEN = "stand-in.for_a-token"


@pytest.fixture
def sender() -> ModuleType:
    spec = importlib.util.spec_from_file_location("alert_discord", KIT / "bin/alert_discord.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def env_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("OP_ENV_DIR", str(tmp_path))
    write_token(tmp_path, f"'{TOKEN}'")
    return tmp_path


def write_token(env_dir: Path, value: str) -> None:
    (env_dir / "api.env").write_text(
        f"OTHER=1\nPERSONA_CONNECTORS_DISCORD_BOT_TOKEN={value}\n", encoding="utf-8"
    )


def discord(sender: ModuleType, monkeypatch: pytest.MonkeyPatch, *answers: object) -> list[Any]:
    """Answer the calls in order (an exception is raised) and return the requests seen."""
    seen: list[Any] = []
    queue = list(answers)

    def open_request(request: object, timeout: float) -> io.BytesIO:
        assert timeout <= 15, "two calls must fit alert.sh's 30 seconds"
        seen.append(request)
        answer = queue.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return io.BytesIO(json.dumps(answer).encode())

    monkeypatch.setattr(sender.OPENER, "open", open_request)
    return seen


@pytest.mark.parametrize("quote", ["", "'", '"'])
def test_the_line_reaches_the_user_and_pings_nobody(
    sender: ModuleType, env_dir: Path, monkeypatch: pytest.MonkeyPatch, quote: str
) -> None:
    write_token(env_dir, f"{quote}{TOKEN}{quote}")
    seen = discord(sender, monkeypatch, {"id": "42"}, {"id": "43"})
    assert sender.main(["alert_discord.py", USER, LINE]) == 0
    opened, message = seen
    assert opened.full_url == "https://discord.com/api/v10/users/@me/channels"
    assert json.loads(opened.data) == {"recipient_id": USER}
    assert message.full_url == "https://discord.com/api/v10/channels/42/messages"
    assert json.loads(message.data) == {"content": LINE, "allowed_mentions": {"parse": []}}
    for request in seen:
        assert request.get_method() == "POST"
        assert request.get_header("Authorization") == f"Bot {TOKEN}"
        assert request.get_header("Content-type") == "application/json"
        assert request.get_header("User-agent").startswith("DiscordBot (")


@pytest.mark.usefixtures("env_dir")
def test_a_long_line_is_cut_to_what_discord_takes(
    sender: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen = discord(sender, monkeypatch, {"id": "42"}, {"id": "43"})
    assert sender.main(["alert_discord.py", USER, "x" * 5000]) == 0
    assert len(json.loads(seen[1].data)["content"]) == 2000


def http_error(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://discord.com", code, "no", None, None)  # type: ignore[arg-type]


@pytest.mark.usefixtures("env_dir")
@pytest.mark.parametrize(
    ("answers", "reason"),
    [
        ([http_error(401)], "Discord answered 401"),
        ([{"id": "42"}, http_error(403)], "Discord answered 403"),
        ([urllib.error.URLError("no route")], "Discord did not answer"),
        ([TimeoutError()], "Discord did not answer"),
        ([http.client.IncompleteRead(b"")], "Discord did not answer"),
        ([{"id": "../x"}], "Discord gave no channel"),
        ([{"message": "odd"}], "Discord gave no channel"),
        ([[]], "an answer this script does not know"),
    ],
)
def test_a_failure_exits_1_and_never_prints_the_token(
    sender: ModuleType,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answers: list[Any],
    reason: str,
) -> None:
    discord(sender, monkeypatch, *answers)
    assert sender.main(["alert_discord.py", USER, LINE]) == 1
    printed = capsys.readouterr()
    assert reason in printed.err
    assert TOKEN not in printed.err + printed.out


@pytest.mark.parametrize("value", ["", "''", "bad token\twith blanks"])
def test_a_missing_or_broken_token_is_said_without_showing_it(
    sender: ModuleType,
    env_dir: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    value: str,
) -> None:
    write_token(env_dir, value)
    assert discord(sender, monkeypatch) == []
    assert sender.main(["alert_discord.py", USER, LINE]) == 1
    printed = capsys.readouterr().err
    assert "PERSONA_CONNECTORS_DISCORD_BOT_TOKEN" in printed
    assert "blanks" not in printed


def test_no_env_file_exits_1(
    sender: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OP_ENV_DIR", str(tmp_path / "missing"))
    assert sender.main(["alert_discord.py", USER, LINE]) == 1


@pytest.mark.parametrize("args", [[], [USER], ["someone", LINE], [USER, "  "], [USER, LINE, "x"]])
def test_wrong_arguments_exit_2(sender: ModuleType, args: list[str]) -> None:
    assert sender.main(["alert_discord.py", *args]) == 2


@pytest.mark.usefixtures("env_dir")
def test_a_redirect_is_refused_so_the_token_goes_nowhere_else(
    sender: ModuleType, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    paths: list[str] = []

    class Redirects(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            self.answer(302)

        def do_GET(self) -> None:
            self.answer(200)

        def answer(self, status: int) -> None:
            paths.append(self.path)
            self.send_response(status)
            self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_args: object) -> None:
            """Keep the test output clean."""

    with http.server.HTTPServer(("127.0.0.1", 0), Redirects) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        monkeypatch.setattr(sender, "API", f"http://127.0.0.1:{server.server_port}")
        assert sender.main(["alert_discord.py", USER, LINE]) == 1
        server.shutdown()
    assert paths == ["/users/@me/channels"]
    assert "Discord answered 302" in capsys.readouterr().err


def test_the_command_itself_exits_1_on_a_failure(tmp_path: Path) -> None:
    run = subprocess.run(
        [sys.executable, str(KIT / "bin/alert_discord.py"), USER, LINE],
        env={**os.environ, "OP_ENV_DIR": str(tmp_path)},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )
    assert run.returncode == 1
    assert "alert_discord: not sent: cannot read" in run.stderr


def test_it_reads_the_servers_env_folder_by_default(
    sender: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OP_ENV_DIR", raising=False)
    read: list[Path] = []
    monkeypatch.setattr(sender, "read_token", lambda path: read.append(path) or TOKEN)
    discord(sender, monkeypatch, {"id": "42"}, {"id": "43"})
    assert sender.main(["alert_discord.py", USER, LINE]) == 0
    assert read == [Path("/opt/open-persona/env/api.env")]

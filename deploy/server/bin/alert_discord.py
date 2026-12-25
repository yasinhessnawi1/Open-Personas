#!/usr/bin/env python3
"""Send one server alert as a Discord direct message from the app's own bot (R9-380).

A notifier for OP_ALERT_CMD in alert.env; bin/alert.sh runs it with the alert line as "$1":

    OP_ALERT_CMD='python3 /opt/open-persona/repo/deploy/server/bin/alert_discord.py <user id> "$1"'

<user id> is the receiver's Discord user id (17 to 20 digits). The receiver must share a
server with the bot, or have written to it. The bot token is read from api.env, so there
is no second copy of it, and it is never printed or put on a command line. Standard
library only: it must work when the api container does not.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "https://discord.com/api/v10"
TOKEN_KEY = "PERSONA_CONNECTORS_DISCORD_BOT_TOKEN"  # noqa: S105 (a setting's name)
MAX_CHARS = 2000
TIMEOUT_S = 10  # per network step; alert.sh stops the whole command after 30 seconds


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: following one would carry the token to another address."""

    def redirect_request(self, *_args: object) -> None:
        return None


OPENER = urllib.request.build_opener(NoRedirect)


class SendError(Exception):
    """Why the alert was not sent, in words that are safe to log."""


def read_token(env_file: Path) -> str:
    """The bot token from api.env, with the quotes render_env.py may put around it."""
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise SendError(f"cannot read {env_file}: {error.strerror}") from None
    values = [line.split("=", 1)[1].strip() for line in lines if line.startswith(f"{TOKEN_KEY}=")]
    token = values[-1] if values else ""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "'\"":
        token = token[1:-1]
    if not token:
        raise SendError(f"{TOKEN_KEY} is not set in {env_file}")
    if not re.fullmatch(r"[A-Za-z0-9._-]+", token):
        raise SendError(f"{TOKEN_KEY} in {env_file} does not look like a bot token")
    return token


def call(path: str, body: dict[str, object], token: str) -> dict[str, object]:
    """POST to Discord and return its answer; a failure names the status, never the token."""
    request = urllib.request.Request(  # noqa: S310 (API is a fixed https address)
        f"{API}{path}",
        data=json.dumps(body).encode(),
        headers={
            "Authorization": f"Bot {token}",
            "Content-Type": "application/json",
            # Discord refuses clients that do not name themselves in this form.
            "User-Agent": "DiscordBot (https://openpersonas.si, 1.0)",
        },
    )
    try:
        with OPENER.open(request, timeout=TIMEOUT_S) as response:
            answer = json.load(response)
    except urllib.error.HTTPError as error:
        raise SendError(f"Discord answered {error.code}") from None
    except (OSError, ValueError, http.client.HTTPException):
        raise SendError("Discord did not answer") from None
    if not isinstance(answer, dict):
        raise SendError("Discord gave an answer this script does not know")
    return answer


def send(user_id: str, line: str, token: str) -> None:
    """Open the direct message channel and send the line as plain text, pinging nobody."""
    channel = call("/users/@me/channels", {"recipient_id": user_id}, token).get("id")
    if not isinstance(channel, str) or not channel.isdigit():
        raise SendError("Discord gave no channel")
    call(
        f"/channels/{channel}/messages",
        {"content": line[:MAX_CHARS], "allowed_mentions": {"parse": []}},
        token,
    )


def main(argv: list[str]) -> int:
    if len(argv) != 3 or not re.fullmatch(r"[0-9]{17,20}", argv[1]) or not argv[2].strip():
        print("usage: alert_discord.py <Discord user id> <alert line>", file=sys.stderr)
        return 2
    env_dir = Path(os.environ.get("OP_ENV_DIR") or "/opt/open-persona/env")
    try:
        send(argv[1], argv[2], read_token(env_dir / "api.env"))
    except SendError as error:
        print(f"alert_discord: not sent: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))

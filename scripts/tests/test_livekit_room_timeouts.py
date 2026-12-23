"""Every LiveKit config the repo ships closes an empty room quickly (R9-204).

Neither config had a ``room:`` section, so nothing in the repo said how long a
room may stay open with nobody in it, and production once held a room for
sixteen days. The agent now leaves when the call ends and deletes the room, and
these settings are the server side backstop: a room nobody joined at all (not
even the agent), or one the deletion missed, closes within minutes. A call whose
caller never joins is not an empty room to the server, because the agent is in
it; the agent ends that call itself (``caller_never_joined_s``). The keys are the
LiveKit server's own (``RoomConfig.EmptyTimeout`` / ``DepartureTimeout``, yaml
``empty_timeout`` / ``departure_timeout``, in seconds) at the pinned v1.13.1.

``packages/livekit/livekit.yaml`` is baked into the image both the Fly app and
the voice host's ``livekit`` service run (deploy/server/docker-compose.voice.yml
builds ``packages/livekit``), so it is the one production config.
``livekit.dev.yaml`` is the community docker-compose config.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

_ROOT = Path(__file__).resolve().parents[2]
_CONFIGS = [_ROOT / "packages" / "livekit" / "livekit.yaml", _ROOT / "livekit.dev.yaml"]
_PINNED_IMAGE = "livekit/livekit-server:v1.13.1"


@pytest.mark.parametrize("path", _CONFIGS, ids=lambda p: p.name)
def test_an_empty_room_closes_within_minutes(path: Path) -> None:
    room = yaml.safe_load(path.read_text(encoding="utf-8")).get("room")

    assert isinstance(room, dict), f"{path.name} has no room section"
    # Nobody joined at all, not even the agent: five minutes.
    assert room.get("empty_timeout") == 300
    # Everyone left (the agent last): the server's own short default, made explicit.
    assert room.get("departure_timeout") == 20


def test_the_server_version_those_keys_were_checked_against_is_still_pinned() -> None:
    """If the image moves, the keys above must be checked against the new version."""
    dockerfile = (_ROOT / "packages" / "livekit" / "Dockerfile").read_text(encoding="utf-8")
    compose = (_ROOT / "docker-compose.yml").read_text(encoding="utf-8")

    assert f"FROM {_PINNED_IMAGE}" in dockerfile
    assert _PINNED_IMAGE in compose

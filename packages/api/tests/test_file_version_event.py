"""Spec FV0 T14: the ``file.version`` event on the real channel (D-FV0-21, criterion 4).

A community app, its real ``UserEventChannel`` and the publisher the app composes into
every ``FileEditService`` (``app.state.on_file_version``):

- a committed edit or rollback, by the user or the persona, publishes exactly one event,
  after the commit (the store already has the new head when it is published);
- a stale edit, a refused edit, a refused rollback and a no-op publish none;
- a failing publish never fails the committed edit;
- the event is recorded in the owner's replay ring like every channel event, so a tab
  that reconnects with an earlier cursor receives it;
- the routes publish through the same composition.
"""

from __future__ import annotations

import json
from functools import partial
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.errors import FileEditConsentRequiredError, StaleFileVersionError
from persona.files.operations import Rollback
from persona_api.realtime.envelope import format_event_id
from persona_api.realtime.events import FileVersionEvent
from persona_api.services.file_edit_service import FileActor, file_edit_service_for
from persona_api.services.file_version_store import PostgresFileVersionStore
from test_file_edit_service import _app, _edit, _World

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder
    from persona_api.realtime.channel import Subscription


class _Tab:
    """One open tab on the owner's channel, and the head the store had at each publish."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.channel = world.state.event_channel
        self.sub: Subscription = self.channel.subscribe(world.owner)
        self.heads_at_publish: list[int] = []
        publish = self.channel.publish

        def _publish(owner_id: str, event: Any) -> None:  # noqa: ANN401
            if isinstance(event, FileVersionEvent):
                store = PostgresFileVersionStore(world.state.rls_engine, owner_id)
                self.heads_at_publish.append(store.head(event.file_id))
            publish(owner_id, event)

        self.channel.publish = _publish

    def events(self) -> list[dict[str, Any]]:
        """Every ``file.version`` frame queued so far, as its data."""
        found: list[dict[str, Any]] = []
        while self.sub.qsize():
            frame = self.sub._queue.get_nowait().decode()  # noqa: SLF001
            lines = dict(line.split(": ", 1) for line in frame.strip().splitlines() if ": " in line)
            if lines.get("event") == "file.version":
                found.append(json.loads(lines["data"]))
        return found


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


def _actor(world: _World, source: str) -> FileActor:
    return FileActor(
        source=source,  # type: ignore[arg-type]
        actor_id=world.owner if source == "user" else world.pid,
        conversation_id=world.conv,
    )


def _edit_through_the_app(world: _World, file: str, edit: Any, source: str = "user") -> Any:  # noqa: ANN401
    """An edit through the service the app composes (its channel publisher included)."""
    service = file_edit_service_for(world.state)
    assert service is not None
    return world.run(
        partial(
            service.edit,
            owner_id=world.owner,
            persona_id=world.pid,
            file=file,
            edit=edit,
            actor=_actor(world, source),
        )
    )


def _rollback_through_the_app(world: _World, file: str, rollback: Rollback, source: str) -> Any:  # noqa: ANN401
    service = file_edit_service_for(world.state)
    assert service is not None
    return world.run(
        partial(
            service.rollback,
            owner_id=world.owner,
            persona_id=world.pid,
            file=file,
            rollback=rollback,
            actor=_actor(world, source),
        )
    )


def _append(text: str, base: int = 1) -> Any:  # noqa: ANN401
    return _edit("txt", {"op": "append_text", "text": text}, base=base)


def test_a_users_edit_publishes_one_event_after_the_commit(world: _World) -> None:
    tab = _Tab(world)
    ref = world.upload("notes.txt", b"one\n", "text/plain")
    tab.events()  # whatever the upload published

    result = _edit_through_the_app(world, ref, _append("two\n"))

    assert tab.events() == [
        {
            "v": 1,
            "type": "file.version",
            "file_id": result.file.file_id,
            "version": 2,
            "persona_id": world.pid,
            "conversation_id": world.conv,
        }
    ]
    assert tab.heads_at_publish == [2]  # the store had the new head: after the commit


def test_a_personas_edit_publishes_one_event(world: _World) -> None:
    tab = _Tab(world)
    file_id = world.produce("notes.txt", b"one\n")

    _edit_through_the_app(world, file_id, _append("two\n"), source="persona_self")

    events = tab.events()
    assert [(e["file_id"], e["version"]) for e in events] == [(file_id, 2)]
    assert tab.heads_at_publish == [2]


@pytest.mark.parametrize("source", ["user", "persona_self"])
def test_a_rollback_publishes_one_event_for_either_actor(world: _World, source: str) -> None:
    tab = _Tab(world)
    file_id = world.produce("notes.txt", b"one\n")
    _edit_through_the_app(world, file_id, _append("two\n"))
    tab.events()

    rolled = _rollback_through_the_app(
        world, file_id, Rollback(base_version=2, to_version=1), source
    )

    assert rolled.version.version == 3  # noqa: PLR2004
    assert [(e["file_id"], e["version"]) for e in tab.events()] == [(file_id, 3)]
    assert tab.heads_at_publish[-1] == 3  # noqa: PLR2004


def test_a_stale_a_refused_or_a_no_op_edit_publishes_nothing(world: _World) -> None:
    tab = _Tab(world)
    ref = world.upload("notes.txt", b"port: 8080\n", "text/plain")
    _edit_through_the_app(world, ref, _append("x\n"))  # version 2, by the user
    tab.events()
    heads = len(tab.heads_at_publish)

    with pytest.raises(StaleFileVersionError):
        _edit_through_the_app(world, ref, _append("x\n", base=7))
    with pytest.raises(StaleFileVersionError):
        _rollback_through_the_app(world, ref, Rollback(base_version=7, to_version=1), "user")
    with pytest.raises(FileEditConsentRequiredError):  # the persona, with no grant
        _edit_through_the_app(world, ref, _append("x\n", base=2), source="persona_self")
    with pytest.raises(FileEditConsentRequiredError):
        _rollback_through_the_app(
            world, ref, Rollback(base_version=2, to_version=1), "persona_self"
        )
    same = {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["port: 8080"]}
    unchanged = _edit_through_the_app(world, ref, _edit("txt", same, base=2))

    assert unchanged.changed is False
    assert tab.events() == []
    assert len(tab.heads_at_publish) == heads


def test_a_failing_publish_never_fails_the_committed_edit(world: _World) -> None:
    tab = _Tab(world)
    file_id = world.produce("notes.txt", b"one\n")

    def _down(owner_id: str, event: Any) -> None:  # noqa: ANN401, ARG001
        raise RuntimeError("the channel is down")

    tab.channel.publish = _down
    result = _edit_through_the_app(world, file_id, _append("two\n"))

    assert result.version.version == 2  # noqa: PLR2004
    store = PostgresFileVersionStore(world.state.rls_engine, world.owner)
    assert store.head(file_id) == 2  # noqa: PLR2004


def test_the_event_is_replayed_to_a_tab_that_reconnects(world: _World) -> None:
    """Recorded in the owner's replay ring like every channel event (A11-D-3)."""
    tab = _Tab(world)
    file_id = world.produce("notes.txt", b"one\n")
    channel = tab.channel
    cursor = format_event_id(channel.epoch, channel._logs[world.owner].latest_seq)  # noqa: SLF001

    _edit_through_the_app(world, file_id, _append("two\n"))

    plan = channel.resume(world.owner, cursor)
    assert plan.kind == "replay"
    (frame,) = [f for f in plan.frames if b"event: file.version" in f]
    assert f'"file_id": "{file_id}"'.encode() in frame


def test_the_edit_route_publishes_through_the_apps_composition(world: _World) -> None:
    tab = _Tab(world)
    file_id = world.produce("notes.txt", b"one\n")

    r = world.client.post(
        f"/v1/personas/{world.pid}/files/{file_id}/edits",
        json={
            "kind": "txt",
            "base_version": 1,
            "operations": [{"op": "append_text", "text": "x\n"}],
        },
    )
    assert r.status_code == 200, r.text
    rolled = world.client.post(
        f"/v1/personas/{world.pid}/files/{file_id}/rollback",
        json={"base_version": 2, "to_version": 1},
    )
    assert rolled.status_code == 200, rolled.text

    assert [(e["file_id"], e["version"]) for e in tab.events()] == [(file_id, 2), (file_id, 3)]

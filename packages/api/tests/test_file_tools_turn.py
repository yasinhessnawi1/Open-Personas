"""Spec FV0 T15: the persona's file tools through the real chat composition.

A community app, its real ``RuntimeFactory`` (the toolbox it composes, the file gateway it
builds per dispatch over the app's ``FileEditService`` and worker pool), the real chat route
and loop, with only the model scripted. Each turn: the model calls ``file_inspect``, then
``file_edit`` with the head it read, then ``file_render``.

- the edit records a version row, publishes one ``file.version`` event on the app's channel
  and writes one ``ToolAuditEvent(action="edit")``;
- a stale edit returns the head and asks for a re-read;
- an uploaded file is refused without the ``file_edit_uploads`` grant, with its sentence,
  and edited once granted;
- one agentic-run case composes the same tools through ``build_agentic_loop``.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient
from persona.backends import ChatResponse
from persona.backends.types import StreamChunk, TokenUsage, ToolCallDelta
from persona.schema.tools import ToolCall
from persona_api.sandbox import (
    SandboxRequestContext,
    reset_sandbox_request_context,
    set_sandbox_request_context,
)
from persona_api.services.file_registry import FileRegistrar
from test_file_edit_consent import _grant
from test_file_edit_service import _app, _World

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder

_USAGE = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)


class _Backend:
    """A scripted model: each round is one tool call (name, args), then a final reply. It
    records the tool results it is shown, so the test reads what the persona saw."""

    provider_name = "anthropic"
    model_name = "scripted"
    max_tokens = 4096

    def __init__(self, rounds: list[tuple[str, dict[str, Any]]]) -> None:
        self.rounds = list(rounds)
        self.offered: list[str] = []

    @property
    def supports_native_tools(self) -> bool:
        return True

    @property
    def supports_vision(self) -> bool:
        return False

    async def chat(self, messages: Any, *, tools: Any = None, **_: Any) -> ChatResponse:  # noqa: ANN401, ARG002
        if tools is not None:
            self.offered = [t.name for t in tools]
        if tools is not None and self.rounds:
            name, args = self.rounds.pop(0)
            return ChatResponse(
                content="",
                tool_calls=[ToolCall(name=name, args=args, call_id=f"c{len(self.rounds)}")],
                usage=_USAGE,
                model=self.model_name,
                provider=self.provider_name,
                latency_ms=0.0,
            )
        return ChatResponse(
            content="Done.",
            tool_calls=[],
            usage=_USAGE,
            model=self.model_name,
            provider=self.provider_name,
            latency_ms=0.0,
        )

    async def chat_stream(
        self,
        messages: Any,  # noqa: ANN401, ARG002
        *,
        tools: Any = None,  # noqa: ANN401
        **_: Any,  # noqa: ANN401
    ) -> AsyncIterator[StreamChunk]:
        if tools is not None:
            self.offered = [t.name for t in tools]
        if self.rounds:
            name, args = self.rounds.pop(0)
            yield StreamChunk(
                delta="",
                tool_call_delta=ToolCallDelta(
                    call_id=f"c{len(self.rounds)}",
                    name_delta=name,
                    arguments_delta=json.dumps(args),
                ),
            )
            yield StreamChunk(delta="", is_final=True, usage=_USAGE)
            return
        yield StreamChunk(delta="Done.", is_final=True, usage=_USAGE)


class _Registry:
    """The tier registry the router calls, every tier the scripted model."""

    def __init__(self, backend: _Backend) -> None:
        self._b = backend

    def get(self, _tier: str) -> _Backend:
        return self._b

    @property
    def configured_tier_names(self) -> tuple[str, ...]:
        return ("frontier", "mid", "small")

    def supports_vision_for(self, _tier: str) -> bool:
        return False

    def metadata_for(self, _tier: str) -> None:
        return None

    def model_name_for(self, _tier: str) -> str:
        return "scripted"

    async def aclose(self) -> None:
        return None


class _Turns:
    """The world's persona, allowed to write files, its conversation and its open tab."""

    def __init__(self, world: _World) -> None:
        self.world = world
        self.pid, self.conv = world.pid, world.conv
        detail = world.client.get(f"/v1/personas/{self.pid}").json()
        raw = yaml.safe_load(detail["yaml"])
        raw["tools"] = [*(raw.get("tools") or []), "file_write"]
        r = world.client.patch(
            f"/v1/personas/{self.pid}", json={"yaml": yaml.safe_dump(raw, sort_keys=False)}
        )
        assert r.status_code == 200, r.text
        self.factory = world.state.build_conversation_loop.__self__
        self.tab = world.state.event_channel.subscribe(world.owner)
        self.offered: list[str] = []

    def produce(self, name: str, data: bytes) -> str:
        """A produced file; returns its id."""
        return self.world.produce(name, data)

    def upload(self, name: str, data: bytes) -> str:
        """A conversation upload; returns its working copy's ref."""
        return self.world.upload(name, data, "text/plain")

    def turn(self, rounds: list[tuple[str, dict[str, Any]]]) -> dict[str, str]:
        """One chat turn through the real route; the tool results the persona saw, by
        tool name (the last of each)."""
        backend = _Backend(rounds)
        self.factory._tier_registry = _Registry(backend)  # noqa: SLF001
        r = self.world.client.post(
            f"/v1/conversations/{self.conv}/messages", json={"content": "please update it"}
        )
        assert r.status_code == 200, r.text
        self.offered = backend.offered
        seen: dict[str, str] = {}
        event = ""
        for line in r.text.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event == "tool_result":
                data = json.loads(line[6:])
                seen[data["tool_name"]] = data["content"]
        return seen

    def events(self) -> list[dict[str, Any]]:
        found = []
        while self.tab.qsize():
            frame = self.tab._queue.get_nowait().decode()  # noqa: SLF001
            if "event: file.version" in frame:
                data = next(x for x in frame.splitlines() if x.startswith("data: "))
                found.append(json.loads(data[6:]))
        return found

    def versions(self, ref: str) -> list[int]:
        """The versions of the file a ref or id names, oldest first."""
        for row in self.world.rows():
            named = {row["id"], row["legacy_ref"], *(v["workspace_path"] for v in row["versions"])}
            document = row["document_ref"]
            if ref in named or (document and f"/{document}." in ref):
                return [v["version"] for v in row["versions"]]
        return []

    def audit(self) -> list[dict[str, Any]]:
        path = self.world.workspace.parent / "audit" / f"{self.pid}.tools.jsonl"
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


@pytest.fixture
def turns(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_Turns]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _Turns(_World(client, tmp_path / "work"))


def _inspect_edit_render(ref: str, base: int) -> list[tuple[str, dict[str, Any]]]:
    return [
        ("file_inspect", {"file": ref}),
        (
            "file_edit",
            {
                "file": ref,
                "base_version": base,
                "operations": [{"op": "append_text", "text": "two\n"}],
            },
        ),
        ("file_render", {"file": ref}),
    ]


def test_inspect_edit_render_in_one_chat_turn(turns: _Turns) -> None:
    ref = turns.produce("notes.txt", b"one\n")
    turns.events()

    seen = turns.turn(_inspect_edit_render(ref, base=1))

    assert {"file_inspect", "file_render", "file_edit"} <= set(turns.offered)
    assert '"head_version":1' in seen["file_inspect"]
    assert "append_text(text)" in seen["file_inspect"]
    assert "version 2" in seen["file_edit"]
    assert "one" in seen["file_render"]
    assert "two" in seen["file_render"]
    assert turns.versions(ref) == [1, 2]
    (event,) = turns.events()
    assert (event["version"], event["persona_id"], event["conversation_id"]) == (
        2,
        turns.pid,
        turns.conv,
    )
    (audit,) = [a for a in turns.audit() if a["tool_name"] == "file_edit"]
    assert (audit["action"], audit["persona_id"], audit["metadata"]["version"]) == (
        "edit",
        turns.pid,
        "2",
    )
    rows = [r for r in turns.world.rows() if r["persona_id"] == turns.pid]
    (v2,) = [v for r in rows for v in r["versions"] if v["version"] == 2]  # noqa: PLR2004
    assert (v2["source"], v2["actor"]) == ("persona_self", turns.pid)


def test_a_stale_edit_returns_the_head(turns: _Turns) -> None:
    ref = turns.produce("notes.txt", b"one\n")
    turns.events()

    seen = turns.turn(
        [
            (
                "file_edit",
                {
                    "file": ref,
                    "base_version": 7,
                    "operations": [{"op": "append_text", "text": "x"}],
                },
            )
        ]
    )

    assert "Stale" in seen["file_edit"]
    assert "head is now version 1" in seen["file_edit"]
    assert "Read it again with file_inspect" in seen["file_edit"]
    assert turns.versions(ref) == [1]
    assert turns.events() == []
    assert [a for a in turns.audit() if a["tool_name"] == "file_edit"] == []


def test_an_upload_is_refused_without_the_grant_and_edited_with_it(turns: _Turns) -> None:
    ref = turns.upload("notes.txt", b"one\n")
    turns.events()

    refused = turns.turn(_inspect_edit_render(ref, base=1))

    assert "Refused (consent_required)" in refused["file_edit"]
    assert "file_edit_uploads" in refused["file_edit"]
    assert turns.events() == []
    _grant(turns.world)
    granted = turns.turn(_inspect_edit_render(ref, base=1))
    assert "version 2" in granted["file_edit"]
    assert [e["version"] for e in turns.events()] == [2]


def test_an_agentic_run_composes_the_same_tools(turns: _Turns) -> None:
    ref = turns.produce("notes.txt", b"one\n")
    turns.events()
    backend = _Backend(_inspect_edit_render(ref, base=1))
    turns.factory._tier_registry = _Registry(backend)  # noqa: SLF001

    async def _run() -> Any:  # noqa: ANN401
        loop = await turns.factory.build_agentic_loop(turns.pid)
        token = set_sandbox_request_context(
            SandboxRequestContext(owner_id=turns.world.owner, conversation_id=turns.conv)
        )
        try:
            return await loop.run("append a line to notes.txt")
        finally:
            reset_sandbox_request_context(token)

    from persona_api.middleware.rls_context import current_user_id

    owner = current_user_id.set(turns.world.owner)
    try:
        run = turns.world.client.portal.call(_run)  # type: ignore[union-attr]
    finally:
        current_user_id.reset(owner)

    assert {"file_inspect", "file_render", "file_edit"} <= set(backend.offered)
    assert run is not None
    assert turns.versions(ref) == [1, 2]
    assert [e["version"] for e in turns.events()] == [2]
    assert [a["action"] for a in turns.audit() if a["tool_name"] == "file_edit"] == ["edit"]


def test_a_shared_path_resolves_to_this_conversations_file(turns: _Turns) -> None:
    """The same bytes and name in two conversations are one path and two files; the turn's
    own conversation's file wins over the newer one (the T13 rule)."""
    here = turns.produce("notes.txt", b"one\n")
    other = turns.world.client.post(
        f"/v1/personas/{turns.pid}/conversations", json={"title": ""}
    ).json()["id"]
    registrar = FileRegistrar(
        rls_engine=turns.world.state.rls_engine,
        file_storage=turns.world.state.file_storage,
        owner_id=turns.world.owner,
        persona_id=turns.pid,
    )
    newer = registrar.register_new(
        b"one\n",
        name="notes.txt",
        origin="produced",
        source="persona_self",
        actor=turns.pid,
        conversation_id=other,
    )
    (path,) = {v["workspace_path"] for r in turns.world.rows() for v in r["versions"]}
    assert newer.file.file_id != here

    seen = turns.turn([("file_inspect", {"file": path})])

    assert f'"file_id":"{here}"' in seen["file_inspect"]


def test_a_ref_no_file_names_yet_is_registered_on_first_read(turns: _Turns) -> None:
    legacy = turns.world.workspace / turns.world.owner / turns.pid / "outputs" / "old.txt"
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"from before\n")
    assert turns.world.rows() == []

    seen = turns.turn([("file_render", {"file": "outputs/old.txt"})])

    assert "from before" in seen["file_render"]
    (row,) = turns.world.rows()
    assert row["legacy_ref"] == "outputs/old.txt"
    assert [v["version"] for v in row["versions"]] == [1]

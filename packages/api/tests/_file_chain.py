"""Spec FV0 T16: the real chain, shared by its community and Postgres suites.

Only the model is scripted. A :class:`ScriptedModel` answers each round of a chat turn
with one tool call and then a short reply; everything else is the app's own: the chat
route and loop, the toolbox ``RuntimeFactory`` composes, the persona's file gateway over
the app's ``FileEditService`` and worker pool, the version store, the ``file.version``
publisher on the app's real channel, and the tool audit logger. Nothing is hand-called.

A :class:`Chain` is one persona and one conversation of a running app, with an open tab
on the owner's channel. The ``check_*`` functions are the cases; each suite runs them
against its own app.
"""

# ruff: noqa: PLR2004 - versions are numbers in these cases.
from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote

from persona.backends import ChatResponse
from persona.backends.types import StreamChunk, TokenUsage, ToolCallDelta
from persona.files.engines import engine_for
from persona.files.operations import FileEdit
from persona.files.paths import PROTECTED_PATH_SENTENCE
from persona.schema.tools import ToolCall
from persona_api.services.artifact_storage import artifact_key
from persona_api.services.document_service import staged_documents_folder
from persona_api.services.file_registry import FileRegistrar, content_hash, version_path
from persona_api.services.file_version_store import PostgresFileVersionStore
from pydantic import TypeAdapter

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Callable, MutableMapping

    from fastapi.testclient import TestClient
    from persona.files.model import FileVersion

EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)
_USAGE = TokenUsage(prompt_tokens=10, completion_tokens=5, total_tokens=15)
_FIXTURES = Path(__file__).resolve().parents[2] / "core" / "tests" / "fixtures"

Round = tuple[str, dict[str, Any]]


class ScriptedModel:
    """The one scripted part: each round is one tool call (name, args), then a reply.

    ``chat_stream`` serves a chat turn and ``chat`` an agentic run. It records the tool
    names it was offered and the messages it was sent.
    """

    provider_name = "anthropic"
    model_name = "scripted"
    max_tokens = 4096

    def __init__(self, rounds: list[Round]) -> None:
        self.rounds = list(rounds)
        self.offered: list[str] = []
        self.sent: list[Any] = []

    @property
    def supports_native_tools(self) -> bool:
        return True

    @property
    def supports_vision(self) -> bool:
        return False

    async def chat(self, messages: Any, *, tools: Any = None, **_: Any) -> ChatResponse:  # noqa: ANN401
        self.sent.append(messages)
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
        messages: Any,  # noqa: ANN401
        *,
        tools: Any = None,  # noqa: ANN401
        **_: Any,  # noqa: ANN401
    ) -> AsyncIterator[StreamChunk]:
        self.sent.append(messages)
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


class ScriptedTiers:
    """The tier registry the router calls: every tier is the scripted model."""

    def __init__(self, model: ScriptedModel) -> None:
        self._model = model

    def get(self, _tier: str) -> ScriptedModel:
        return self._model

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


@dataclass(frozen=True)
class KindCase:
    """One kind's chain: its file, one documented edit, and what its render shows."""

    kind: str
    name: str
    media: str
    body: Callable[[], bytes]
    op: dict[str, Any]
    shows: str

    def edit(self, base: int = 1) -> Any:  # noqa: ANN401
        return EDIT.validate_python(
            {"kind": self.kind, "base_version": base, "operations": [self.op]}
        )


def _fixture(kind: str, name: str) -> Callable[[], bytes]:
    return lambda: (_FIXTURES / kind / name).read_bytes()


#: Every kind with an engine (D-FV0-28's first cut), each with a documented operation.
KINDS = [
    KindCase(
        "txt",
        "notes.txt",
        "text/plain",
        lambda: b"port: 8080\nhost: a\n",
        {"op": "replace_lines", "start_line": 1, "end_line": 1, "lines": ["port: 9090"]},
        "port: 9090",
    ),
    KindCase(
        "md",
        "plan.md",
        "text/markdown",
        lambda: b"# Title\n\nbody\n",
        {"op": "insert_lines", "before_line": 3, "lines": ["## Part two"]},
        "## Part two",
    ),
    KindCase(
        "csv",
        "ledger.csv",
        "text/csv",
        lambda: b"name,note\r\nada,first\r\n",
        {"op": "set_cell", "row": 2, "column": 2, "value": "second"},
        "second",
    ),
    KindCase(
        "json",
        "config.json",
        "application/json",
        lambda: b'{\n  "p": 12.50\n}',
        {"op": "set", "pointer": "/q", "value": '"quarterly"'},
        "quarterly",
    ),
    KindCase(
        "xlsx",
        "pivot.xlsx",
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        _fixture("xlsx", "libreoffice_pivot.xlsx"),
        {"op": "set_cells", "sheet": "Data", "cells": [{"ref": "B7", "value": "twelve"}]},
        "B7: twelve",
    ),
    KindCase(
        "docx",
        "lease.docx",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        _fixture("docx", "libreoffice_combined.docx"),
        {"op": "replace_run_text", "paragraph": 1, "run": 1, "text": "The lease runs, "},
        "The lease runs, bold text",
    ),
    KindCase(
        "pptx",
        "deck.pptx",
        "application/vnd.openxmlformats-officedocument.presentationml.presentation",
        _fixture("pptx", "libreoffice_combined.pptx"),
        {
            "op": "replace_run_text",
            "slide": 1,
            "shape_id": 14,
            "paragraph": 1,
            "run": 1,
            "text": "Changed by the persona ",
        },
        "Changed by the persona bold",
    ),
    KindCase(
        "pdf",
        "form.pdf",
        "application/pdf",
        _fixture("pdf", "libreoffice_form.pdf"),
        {"op": "fill_fields", "fields": [{"name": "name", "value": "Ada Lovelace"}]},
        "field name (text) = 'Ada Lovelace'",
    ),
]


class Chain:
    """One persona and one conversation of a running app, as the real chain sees them."""

    def __init__(  # noqa: PLR0913 - the app, its owner and how its records are read
        self,
        client: TestClient,
        *,
        owner: str,
        persona_id: str,
        conversation_id: str,
        audit: Callable[[], list[dict[str, Any]]],
        headers: dict[str, str] | None = None,
    ) -> None:
        self.client = client
        self.state: Any = client.app.state  # type: ignore[attr-defined]
        self.owner, self.pid, self.conv = owner, persona_id, conversation_id
        self.headers = headers or {}
        self._audit = audit
        self.factory = self.state.build_conversation_loop.__self__
        self.tab = self.state.event_channel.subscribe(owner)
        self.model: ScriptedModel | None = None

    # ----- the persona's side: a real chat turn ---------------------------------------------

    def turn(self, rounds: list[Round], content: str = "please work on the file") -> list[Any]:
        """One chat turn through the real route; every tool result the persona saw, in
        order, as (tool name, content)."""
        self.model = ScriptedModel(rounds)
        tiers = ScriptedTiers(self.model)
        self.factory._tier_registry = tiers  # noqa: SLF001
        if self.factory._free_tier_registry is not None:  # noqa: SLF001 - hosted plan gating
            self.factory._free_tier_registry = tiers  # noqa: SLF001
        r = self.client.post(
            f"/v1/conversations/{self.conv}/messages",
            json={"content": content},
            headers=self.headers,
        )
        assert r.status_code == 200, r.text
        seen: list[Any] = []
        event = ""
        for line in r.text.splitlines():
            if line.startswith("event: "):
                event = line[7:]
            elif line.startswith("data: ") and event == "tool_result":
                data = json.loads(line[6:])
                seen.append((data["tool_name"], data["content"]))
        assert len(seen) == len(rounds), r.text
        return seen

    # ----- the user's side: the real routes -------------------------------------------------

    def post(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        return self.client.post(path, headers=self.headers, **kwargs)

    def get(self, path: str, **kwargs: Any) -> Any:  # noqa: ANN401
        return self.client.get(path, headers=self.headers, **kwargs)

    def upload(self, name: str, data: bytes, media: str) -> str:
        """A conversation upload; its working copy's ref."""
        r = self.post(
            f"/v1/personas/{self.pid}/uploads",
            files={"file": (name, data, media)},
            data={"conversation_id": self.conv},
        )
        assert r.status_code == 201, r.text
        return f"conversations/{self.conv}/documents/{r.json()['doc_ref']}{Path(name).suffix}"

    def grant(self) -> None:
        r = self.post(f"/v1/personas/{self.pid}/tools", json={"tool_name": "file_edit_uploads"})
        assert r.status_code == 200, r.text

    def raw(self, method: str, path: str) -> tuple[int, Any]:
        """``method`` on ``path`` exactly as written, as ``curl --path-as-is`` sends it (an
        HTTP client folds ``./`` and ``x/../`` away)."""
        sent: list[MutableMapping[str, Any]] = []
        headers = [(b"host", b"testserver")] + [
            (k.lower().encode(), v.encode()) for k, v in self.headers.items()
        ]

        async def _call() -> None:
            async def receive() -> dict[str, Any]:
                return {"type": "http.request", "body": b"", "more_body": False}

            async def send(message: MutableMapping[str, Any]) -> None:
                sent.append(message)

            scope = {
                "type": "http",
                "asgi": {"version": "3.0"},
                "http_version": "1.1",
                "method": method,
                "scheme": "http",
                "path": unquote(path),
                "raw_path": path.encode(),
                "root_path": "",
                "query_string": b"",
                "headers": headers,
                "client": ("testclient", 50000),
                "server": ("testserver", 80),
                "state": self.client.app_state.copy(),
                "extensions": {},
            }
            await self.client.app(scope, receive, send)

        assert self.client.portal is not None
        self.client.portal.call(_call)
        status = next(m["status"] for m in sent if m["type"] == "http.response.start")
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        return status, json.loads(body) if body else None

    # ----- what was recorded ----------------------------------------------------------------

    def produce(self, name: str, data: bytes) -> str:
        """A file the persona made in this conversation (as a producer registers it)."""
        return (
            FileRegistrar(
                rls_engine=self.state.rls_engine,
                file_storage=self.state.file_storage,
                owner_id=self.owner,
                persona_id=self.pid,
            )
            .register_new(
                data,
                name=name,
                origin="produced",
                source="persona_self",
                actor=self.pid,
                conversation_id=self.conv,
            )
            .file.file_id
        )

    def store(self) -> PostgresFileVersionStore:
        return PostgresFileVersionStore(self.state.rls_engine, self.owner)

    def versions(self, file_id: str) -> list[FileVersion]:
        return list(self.store().versions(file_id))

    def file_for(self, ref: str) -> str:
        r = self.get(f"/v1/personas/{self.pid}/files/resolve", params={"ref": ref})
        assert r.status_code == 200, r.text
        return str(r.json()["file"]["file_id"])

    def all_versions(self) -> list[tuple[str, FileVersion]]:
        files, _ = self.store().list_files(self.pid, None, limit=200)
        return [(f.file_id, v) for f in files for v in self.store().versions(f.file_id)]

    def bytes_at(self, relative: str) -> bytes:
        data: bytes = self.state.file_storage.get(artifact_key(self.owner, self.pid, relative))
        return data

    def put(self, relative: str, data: bytes) -> None:
        """Bytes at a path no file names, as a workspace from before FV0 has them."""
        key = artifact_key(self.owner, self.pid, relative)
        self.state.file_storage.put(key, data, content_type="application/octet-stream")

    def frames(self) -> list[dict[str, Any]]:
        """The ``file.version`` frames on the owner's open tab since the last call."""
        found = []
        while self.tab.qsize():
            frame = self.tab._queue.get_nowait().decode()  # noqa: SLF001
            if "event: file.version" in frame:
                data = next(x for x in frame.splitlines() if x.startswith("data: "))
                found.append(json.loads(data[6:]))
        return found

    def edits_audited(self) -> list[dict[str, Any]]:
        return [a for a in self._audit() if a["tool_name"] == "file_edit"]


def _content(seen: list[Any], tool: str) -> list[str]:
    return [content for name, content in seen if name == tool]


def _one(seen: list[Any], tool: str) -> str:
    (content,) = _content(seen, tool)
    return content


# ----- criterion 7 (and 1, 2): the chain for every kind -------------------------------------


def check_the_chain(chain: Chain, case: KindCase) -> None:
    """Inspect, edit from the head, a version row with its provenance, the edited bytes
    stored, one ``file.version`` frame and one audit line; the next turn renders the new
    head."""
    data = case.body()
    file_id = chain.produce(case.name, data)
    chain.frames()
    expected = engine_for(case.kind).apply(data, case.edit()).data

    seen = chain.turn(
        [
            ("file_inspect", {"file": file_id}),
            ("file_edit", {"file": file_id, "base_version": 1, "operations": [case.op]}),
        ]
    )

    inspected = json.loads(_one(seen, "file_inspect"))
    assert (inspected["file"]["head_version"], inspected["version"]) == (1, 1)
    assert inspected["read"]["kind"] == case.kind
    assert any(line.startswith(f"{case.op['op']}(") for line in inspected["edit_with"])
    assert _one(seen, "file_edit").startswith(f"Saved {case.name} as version 2.")
    v1, v2 = chain.versions(file_id)
    assert (v2.version, v2.source, v2.actor, v2.conversation_id) == (
        2,
        "persona_self",
        chain.pid,
        chain.conv,
    )
    assert chain.store().version(file_id, 2).operations[0]["op"] == case.op["op"]
    assert v2.created_at >= v1.created_at
    assert v2.workspace_path == version_path(expected, case.name)
    assert chain.bytes_at(v2.workspace_path) == expected  # what the worker's engine made
    assert chain.bytes_at(v1.workspace_path) == data  # version 1 kept
    assert [
        (f["file_id"], f["version"], f["persona_id"], f["conversation_id"]) for f in chain.frames()
    ] == [(file_id, 2, chain.pid, chain.conv)]
    (audit,) = [a for a in chain.edits_audited() if a["resource"] == file_id]
    assert (audit["action"], audit["persona_id"], audit["metadata"]["version"]) == (
        "edit",
        chain.pid,
        "2",
    )

    rendered = _one(chain.turn([("file_render", {"file": file_id})]), "file_render")

    assert rendered.splitlines()[0] == f"{case.name} ({case.kind}), version 2 of 2"
    assert case.shows in rendered


# ----- criterion 2 and 4: the user's rollback, seen on the persona's next read --------------


def check_a_user_rollback_is_the_personas_next_read(chain: Chain) -> None:
    file_id = chain.produce("notes.txt", b"first draft\n")
    edit = {"op": "append_text", "text": "persona line\n"}
    chain.turn([("file_edit", {"file": file_id, "base_version": 1, "operations": [edit]})])
    chain.frames()

    rolled = chain.post(
        f"/v1/personas/{chain.pid}/files/{file_id}/rollback",
        params={"conversation_id": chain.conv},
        json={"base_version": 2, "to_version": 1},
    )
    assert rolled.status_code == 200, rolled.text

    v1, _, v3 = chain.versions(file_id)
    assert (v3.version, v3.source, v3.actor, v3.restored_from) == (3, "user", chain.owner, 1)
    assert chain.bytes_at(v3.workspace_path) == chain.bytes_at(v1.workspace_path)
    assert [(f["file_id"], f["version"]) for f in chain.frames()] == [(file_id, 3)]
    seen = chain.turn([("file_inspect", {"file": file_id}), ("file_render", {"file": file_id})])
    inspected = json.loads(_one(seen, "file_inspect"))
    assert inspected["file"]["head_version"] == 3
    assert [line["text"] for line in inspected["read"]["lines"]] == ["first draft"]
    rendered = _one(seen, "file_render")
    assert rendered.splitlines()[0] == "notes.txt (txt), version 3 of 3"
    assert "persona line" not in rendered


# ----- criterion 3 and 4: a user's edit makes the persona's edit stale ----------------------


def check_a_stale_edit_is_refused_with_the_head(chain: Chain) -> None:
    file_id = chain.produce("notes.txt", b"one\n")
    first = chain.turn([("file_inspect", {"file": file_id})])
    assert json.loads(_one(first, "file_inspect"))["file"]["head_version"] == 1
    user_edit = {"op": "append_text", "text": "the user's line\n"}
    r = chain.post(
        f"/v1/personas/{chain.pid}/files/{file_id}/edits",
        json={"kind": "txt", "base_version": 1, "operations": [user_edit]},
    )
    assert r.status_code == 200, r.text
    chain.frames()
    mine = {"op": "append_text", "text": "the persona's line\n"}

    seen = chain.turn(
        [
            ("file_edit", {"file": file_id, "base_version": 1, "operations": [mine]}),
            ("file_inspect", {"file": file_id}),
            ("file_edit", {"file": file_id, "base_version": 2, "operations": [mine]}),
        ]
    )

    stale, redone = _content(seen, "file_edit")
    assert stale == (
        "Stale: the file changed since version 1; its head is now version 2. Read it again "
        "with file_inspect, then redo the edit from version 2. Nothing was changed."
    )
    reread = json.loads(_one(seen, "file_inspect"))
    assert [line["text"] for line in reread["read"]["lines"]] == ["one", "the user's line"]
    assert redone.startswith("Saved notes.txt as version 3.")
    v3 = chain.versions(file_id)[-1]
    assert chain.bytes_at(v3.workspace_path) == b"one\nthe user's line\nthe persona's line\n"
    assert [f["version"] for f in chain.frames()] == [3]  # nothing for the stale one
    assert [a["metadata"]["version"] for a in chain.edits_audited()] == ["3"]


# ----- criterion 5 and Review B (B-H1, B-H2): both doors refuse in lockstep -----------------


def check_both_doors_refuse_an_upload_in_lockstep(chain: Chain) -> None:
    """Without the grant, ``file_edit`` refuses every name of an uploaded file and
    ``file_write`` refuses every protected path, in one real turn; with it, the edit
    lands and the byte writer still refuses."""
    data = b"terms v1\n"
    working = chain.upload("terms.txt", data, "text/plain")
    file_id = chain.file_for(working)
    v1_path = chain.versions(file_id)[0].workspace_path
    old = b"old upload\n"
    legacy = f"uploads/{content_hash(old)}.txt"
    chain.put(legacy, old)  # a content-addressed upload from before FV0
    protected = {
        "working copy": working,
        "version": v1_path,
        "document sidecar": working.rsplit(".", 1)[0] + ".meta.json",
        "version sidecar": v1_path + ".f5.json",
        "content address": legacy,
    }
    edit = [{"op": "append_text", "text": "persona\n"}]
    chain.frames()

    refused: list[Any] = []
    for path in protected.values():  # one turn per path: a turn has at most five tool rounds
        refused += chain.turn(
            [
                ("file_edit", {"file": path, "base_version": 1, "operations": edit}),
                ("file_write", {"path": path, "content": "overwritten\n"}),
            ]
        )

    edits, writes = _content(refused, "file_edit"), _content(refused, "file_write")
    for label, answer in zip(protected, edits, strict=True):
        assert answer.startswith("Refused ("), (label, answer)
        assert answer.endswith("Nothing was changed."), (label, answer)
    consent = [a for a in edits if a.startswith("Refused (consent_required)")]
    assert len(consent) == 3  # the working copy, its version and the old upload
    assert all("file_edit_uploads" in a for a in consent)
    assert writes == [f"FileEditRequired: {PROTECTED_PATH_SENTENCE}"] * len(protected)
    assert [v.version for v in chain.versions(file_id)] == [1]
    assert chain.bytes_at(working) == data
    assert chain.bytes_at(legacy) == old
    assert chain.frames() == []

    chain.grant()
    granted = chain.turn(
        [
            ("file_edit", {"file": working, "base_version": 1, "operations": edit}),
            ("file_write", {"path": working, "content": "overwritten\n"}),
        ]
    )

    assert _one(granted, "file_edit").startswith("Saved terms.txt as version 2.")
    assert _one(granted, "file_write") == f"FileEditRequired: {PROTECTED_PATH_SENTENCE}"
    assert chain.bytes_at(working) == b"terms v1\npersona\n"  # the edit, not the write
    assert [f["version"] for f in chain.frames()] == [2]


# ----- Review B (B-M1): no version at a by-name or a staged path ----------------------------


def check_a_by_name_and_a_staged_ref_record_no_version_at_their_path(chain: Chain) -> None:
    chain.put("uploads/report.txt", b"by name\n")  # a by-name path from before FV0
    chain.upload("contract.txt", b"confidential terms\n", "text/plain")
    before = len(chain.all_versions())

    # The real turn stages its documents for the tools, in the conversation's own folder.
    staged_path = f"uploads/{chain.conv}/contract.txt"
    seen = chain.turn(
        [
            ("file_inspect", {"file": staged_path}),
            ("file_inspect", {"file": "uploads/report.txt"}),
        ]
    )

    staged, by_name = _content(seen, "file_inspect")
    assert json.loads(staged)["file"]["name"] == "contract.txt"  # the document itself
    assert json.loads(by_name)["file"]["origin"] == "uploaded"
    recorded = chain.all_versions()
    assert len(recorded) == before + 1  # the by-name file's version 1, nothing staged
    paths = {v.workspace_path for _, v in recorded}
    assert "uploads/report.txt" not in paths
    assert staged_path not in paths
    assert version_path(b"by name\n", "report.txt") in paths  # copied, not in place

    chain.grant()
    edit = [{"op": "append_text", "text": "edited\n"}]
    chain.turn(
        [("file_edit", {"file": "uploads/report.txt", "base_version": 1, "operations": edit})]
    )

    assert chain.bytes_at("uploads/report.txt") == b"by name\n"  # the by-name bytes stay
    file_id = chain.file_for("uploads/report.txt")
    v1, v2 = chain.versions(file_id)
    assert chain.bytes_at(v1.workspace_path) == b"by name\n"
    assert chain.bytes_at(v2.workspace_path) == b"by name\nedited\n"


# ----- The path the prompt gives for an attached document -----------------------------------


def check_the_path_in_the_prompt_edits_the_document(chain: Chain) -> None:
    """The prompt names ``<files_folder>/<filename>``, which is a copy staged for the tools.
    A persona that follows it reads and changes the document, under the document's rules."""
    chain.upload("terms.txt", b"terms v1\n", "text/plain")
    path = f"{staged_documents_folder(chain.conv)}/terms.txt"
    change = {
        "file": path,
        "base_version": 1,
        "operations": [{"op": "append_text", "text": "persona\n"}],
    }

    seen = chain.turn([("file_inspect", {"file": path}), ("file_edit", change)])

    file = json.loads(_one(seen, "file_inspect"))["file"]
    assert (file["name"], file["origin"]) == ("terms.txt", "uploaded")
    assert _one(seen, "file_edit").startswith("Refused (consent_required)")

    chain.grant()
    granted = chain.turn([("file_edit", change)])

    assert _one(granted, "file_edit").startswith("Saved terms.txt as version 2.")
    v1, v2 = chain.versions(file["file_id"])
    assert chain.bytes_at(v1.workspace_path) == b"terms v1\n"
    assert chain.bytes_at(v2.workspace_path) == b"terms v1\npersona\n"


# ----- Review B (B-H3): a mangled delete leaves the persona's version -----------------------

MANGLED = [
    "files//{h}/{n}",
    "files/{h}//{n}",
    "files/%2E/{h}/{n}",
    "files/%252E/{h}/{n}",
    "files/./{h}/{n}",
    "files/x/../{h}/{n}",
    "FILES/{h}/{n}",
]


def check_a_mangled_delete_leaves_the_bytes(chain: Chain) -> None:
    file_id = chain.produce("notes.txt", b"one\n")
    edit = [{"op": "append_text", "text": "two\n"}]
    chain.turn([("file_edit", {"file": file_id, "base_version": 1, "operations": edit})])
    v2 = chain.versions(file_id)[-1]
    h, n = v2.workspace_path.split("/")[1:]

    for spelling in MANGLED:
        url = f"/v1/personas/{chain.pid}/artifacts/" + spelling.format(h=h, n=n)
        status, body = chain.raw("DELETE", url)
        assert (status, body["error"]) == (404, "non_canonical_ref"), spelling

    served = chain.get(f"/v1/personas/{chain.pid}/files/{file_id}/versions/2/content")
    assert served.content == b"one\ntwo\n"
    assert [v.version for v in chain.versions(file_id)] == [1, 2]
    rendered = _one(chain.turn([("file_render", {"file": file_id})]), "file_render")
    assert rendered.splitlines()[0] == "notes.txt (txt), version 2 of 2"
    assert "two" in rendered

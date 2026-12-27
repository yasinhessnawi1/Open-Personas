"""Spec FV0 T11: an edited document and its index, on Postgres through the real index job.

The hosted app (the app role under RLS) uploads and edits through its real routes and edit
service; the index runs as the real ``document_ingest`` job on the real A0 worker, into the
real ``memory_chunks`` table; retrieval is the real turn path (``build_document_context``).

- After an edit, search returns only the new text, and the re-index counts against the
  owner's hourly quota; the turn says the new text is being indexed, with N of M parts.
- A slice running when the edit lands is superseded (a hook lands the edit between two of
  its batches): it writes no chunk and no progress for the old version after the edit.
- Retrieval filters on the file version, so chunks of the old version written after the
  edit by another process (a real second Python process here) are never searched.
- A full backlog leaves the edited document ``pending`` and the edit stands; a later
  pick-up puts it back.
- Several edits before the index runs make one re-index, of the last version.
- A document deleted while its edit writes (a hook lands the delete there) is not
  brought back: the edit removes what it wrote.
"""

# ruff: noqa: PLC0415, SLF001 - imports local to fixtures; the hooks wrap private steps.
from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import threading
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from fastapi.testclient import TestClient
from persona.files.operations import FileEdit
from persona.jobs import JobRegistry
from persona.stores.document_store import DocumentStore
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.jobs import JobQueue, Worker
from persona_api.middleware.rls_context import make_rls_engine
from persona_api.services import document_index, document_service, file_lifecycle
from persona_api.services.document_index import (
    MAX_PENDING_DOCUMENTS_PER_OWNER,
    DocumentIndexDeps,
    DocumentIndexer,
    JobDocumentIndexScheduler,
    PostgresIndexBacklog,
    PostgresIndexQuota,
    register_document_index_handler,
)
from persona_api.services.file_edit_service import FileActor, file_edit_service_for
from pydantic import TypeAdapter
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_A = "u_index_a"
_EDIT: TypeAdapter[Any] = TypeAdapter(FileEdit)
_LINES = 40
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: assistant\n"
    "  background: Helps.\n"
    "  language_default: en\n"
    "  constraints: []\n"
)


def _body(word: str) -> bytes:
    return "\n".join(f"Line {n} {word}. " + f"{word} " * 60 for n in range(_LINES)).encode()


def _rewrite_all(word: str, base: int) -> Any:  # noqa: ANN401
    lines = [f"Line {n} {word}. " + f"{word} " * 60 for n in range(_LINES)]
    op = {"op": "replace_lines", "start_line": 1, "end_line": _LINES, "lines": lines}
    return _EDIT.validate_python({"kind": "txt", "base_version": base, "operations": [op]})


class _World:
    def __init__(self, client: TestClient, su: Engine) -> None:
        self.client, self.su = client, su
        self.state: Any = client.app.state  # type: ignore[attr-defined]
        self.rls: Engine = self.state.rls_engine
        self.storage = self.state.file_storage
        # The index runs only when a test drives the real worker.
        self.scheduler = JobDocumentIndexScheduler(JobQueue(self.rls), self.storage)
        self.state.document_index_scheduler = self.scheduler
        self.indexer = DocumentIndexer()
        self.registry = JobRegistry()
        self.before_index_write: Any = None
        register_document_index_handler(
            self.registry,
            deps=DocumentIndexDeps(
                file_storage=self.storage,
                document_store=self.index_store,
                indexer=self.indexer,
                quota=PostgresIndexQuota(self.rls),
                backlog=PostgresIndexBacklog(self.rls),
            ),
            rls_engine=self.rls,
        )
        self.worker = Worker(
            dispatch_engine=su, rls_engine=self.rls, registry=self.registry, worker_id="w"
        )
        headers = {"Authorization": f"Bearer {_A}"}
        self.pid = str(
            client.post("/v1/personas", json={"yaml": _YAML}, headers=headers).json()["id"]
        )
        self.conv = str(
            client.post(
                f"/v1/personas/{self.pid}/conversations", json={"title": ""}, headers=headers
            ).json()["id"]
        )

    def chunks_store(self) -> DocumentStore:
        return self.state.build_document_store()  # type: ignore[no-any-return]

    def index_store(self) -> Any:  # noqa: ANN401
        """The index's chunk store: the app's, with a hook before each write (which the
        index makes holding the document's fence)."""
        world, store = self, self.chunks_store()

        class _Hooked:
            def __getattr__(self, name: str) -> Any:  # noqa: ANN401
                return getattr(store, name)

            def write(self, conversation_id: str, chunks: list[Any]) -> None:
                if world.before_index_write is not None:
                    world.before_index_write()
                store.write(conversation_id, chunks)

        return _Hooked()

    def upload(self, word: str = "oldword") -> tuple[str, str]:
        r = self.client.post(
            f"/v1/personas/{self.pid}/uploads",
            files={"file": ("notes.txt", _body(word), "text/plain")},
            data={"conversation_id": self.conv},
            headers={"Authorization": f"Bearer {_A}"},
        )
        assert r.status_code == 201, r.text
        doc_ref = str(r.json()["doc_ref"])
        assert r.json()["strategy"] == "retrieval"
        return doc_ref, f"conversations/{self.conv}/documents/{doc_ref}.txt"

    def edit(self, ref: str, edit: Any, **service: Any) -> Any:  # noqa: ANN401
        built = file_edit_service_for(self.state, **service)
        assert built is not None
        actor = FileActor(source="user", actor_id=_A, conversation_id=self.conv)
        return self.client.portal.call(  # type: ignore[union-attr]
            partial(built.edit, owner_id=_A, persona_id=self.pid, file=ref, edit=edit, actor=actor)
        )

    def index(self) -> None:
        """Run the owner's index turns on the real worker until none is due."""
        for _ in range(200):
            if not asyncio.run(self.worker.run_once(batch=1)):
                return
        pytest.fail("the index never finished")

    def document(self) -> Any:  # noqa: ANN401
        refs = document_service.list_for_conversation(
            file_storage=self.storage, owner_id=_A, persona_id=self.pid, conversation_id=self.conv
        )
        return refs[0] if refs else None

    def chunks(self) -> list[tuple[str, str | None]]:
        """Every chunk of the conversation, as stored: (text, file_version)."""
        with self.su.connect() as conn:
            rows = conn.execute(
                text(
                    "SELECT text, metadata->>'file_version' FROM memory_chunks "
                    "WHERE persona_id = :c AND kind = 'document' ORDER BY id"
                ),
                {"c": self.conv},
            ).all()
        return [(r[0], r[1]) for r in rows]

    def search(self) -> list[str]:
        """What a turn retrieves from the document (every chunk it may see), in the
        owner's RLS scope as their request has it."""

        async def _as_the_owner(**values: Any) -> Any:  # noqa: ANN401
            from persona_api.middleware.rls_context import current_user_id

            token = current_user_id.set(_A)
            try:
                return await document_service.build_document_context(**values)
            finally:
                current_user_id.reset(token)

        context = self.client.portal.call(  # type: ignore[union-attr]
            partial(
                _as_the_owner,
                file_storage=self.storage,
                owner_id=_A,
                persona_id=self.pid,
                conversation_id=self.conv,
                user_message="newword oldword",
                document_store=self.chunks_store(),
                parser=self.state.document_parser,
                retrieval_top_k=200,
            )
        )
        return [chunk.text for chunk in context.retrieved_chunks]

    def quota(self) -> int:
        return PostgresIndexQuota(self.rls).used(_A)


@pytest.fixture
def world(
    migrated_engine: Engine,  # noqa: ARG001 - the schema and grants
    embedder: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[_World]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    from persona_api.services import persona_service

    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    monkeypatch.setenv("PERSONA_DOC_INJECT_THRESHOLD", "100")
    app = create_app(
        APIConfig(
            app_database_url=app_url,
            audit_root=str(tmp_path / "audit"),
            workspace_root=tmp_path / "workspace",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    with TestClient(app) as client:
        app.state.verify_token = _verify
        app.state.embedder = embedder
        if hasattr(app.state, "tier_registry"):
            app.state.tier_registry = None
        su = make_rls_engine(os.environ["DATABASE_URL"])
        with su.begin() as conn:
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                {"i": _A, "e": f"{_A}@x.test"},
            )
        world = _World(client, su)
        yield world
        world.indexer.close()
        with su.begin() as conn:
            conn.execute(text("DELETE FROM audit_log WHERE user_id = :a"), {"a": _A})
            conn.execute(text("DELETE FROM users WHERE id = :a"), {"a": _A})
        su.dispose()


def test_after_an_edit_search_returns_only_the_new_text(world: _World) -> None:
    _, ref = world.upload()
    world.index()
    first = len(world.chunks())
    assert first > 0
    before = world.search()
    assert before
    assert all("oldword" in t for t in before)

    world.edit(ref, _rewrite_all("newword", base=1))

    document = world.document()
    assert (document.file_version, document.index_state, document.chunks_indexed) == (
        2,
        "pending",
        0,
    )
    assert world.chunks() == []  # the old version's chunks went with the edit
    total = document.chunks_total
    assert total is not None
    assert total > 0
    assert document_service.document_note(document) == (
        f'"notes.txt" was edited; its new text is being indexed (0 of {total} parts searchable).'
    )

    world.index()

    stored = world.chunks()
    assert len(stored) == total
    assert {version for _, version in stored} == {"2"}
    found = world.search()
    assert found
    assert all("newword" in t and "oldword" not in t for t in found)
    document = world.document()
    assert (document.index_state, document.chunks_indexed) == ("ready", total)
    assert document_service.document_note(document) is None
    assert world.quota() == first + total  # the re-index counts against the hour


def test_a_slice_running_when_the_edit_lands_writes_nothing_for_the_old_version(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, ref = world.upload()
    real_pace = document_index._pace
    landed: list[int] = []

    def _edit_between_batches(cpu_seconds: float, duty: float) -> None:
        """After the slice's first batch (outside its fence), the edit lands."""
        if not landed:
            landed.append(len(world.chunks()))
            world.edit(ref, _rewrite_all("newword", base=1))
        real_pace(cpu_seconds, duty)

    monkeypatch.setattr(document_index, "_pace", _edit_between_batches)
    assert asyncio.run(world.worker.run_once(batch=1)) == 1  # one slice, the edit inside it
    monkeypatch.setattr(document_index, "_pace", real_pace)

    assert landed == [document_index.EMBED_BATCH]  # the edit landed after one batch
    assert world.chunks() == []  # nothing of the old version after the edit
    progress = document_service.read_index_progress(
        world.storage,
        f"{_A}/{world.pid}/{ref}",
    )
    assert progress is not None
    assert (progress.state, progress.file_version) == ("pending", 2)  # the edit's, untouched

    world.index()
    assert {version for _, version in world.chunks()} == {"2"}
    found = world.search()
    assert found
    assert all("oldword" not in t for t in found)


_STALE_WRITER = """
import hashlib, math, sys
from datetime import UTC, datetime
from persona.schema.chunks import PersonaChunk
from persona.stores.postgres import PostgresBackend
from sqlalchemy import create_engine

class Hash384:
    model_name = "test-hash-embedder-384"
    dimension = 384
    def encode(self, texts):
        out = []
        for text in texts:
            b, n = [], 0
            while len(b) < 384:
                b.extend(hashlib.sha256(f"{text}:{n}".encode()).digest()); n += 1
            v = [(x / 255.0) - 0.5 for x in b[:384]]
            s = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / s for x in v])
        return out

url, conv, doc_ref = sys.argv[1:4]
backend = PostgresBackend(engine=create_engine(url), embedder=Hash384())
backend.upsert(
    persona_id=conv,
    store_kind="document",
    chunks=[
        PersonaChunk(
            id=f"{conv}::document::{doc_ref}::{n:04d}",
            text=f"oldword stale chunk {n}",
            metadata={"doc_ref": doc_ref, "format": "txt", "title": "notes.txt",
                      "file_version": "1"},
            created_at=datetime.now(UTC),
        )
        for n in range(3)
    ],
)
"""


def test_old_version_chunks_another_process_writes_after_the_edit_are_never_searched(
    world: _World,
) -> None:
    """A slice in the index process (``background/run_worker.py``) is past this process's
    fence: here a real second process writes old-version chunks after the edit."""
    doc_ref, ref = world.upload()
    world.index()
    world.edit(ref, _rewrite_all("newword", base=1))

    url = os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg")
    subprocess.run(  # noqa: S603 - our own interpreter and script
        [sys.executable, "-c", _STALE_WRITER, url, world.conv, doc_ref], check=True
    )
    assert [v for _, v in world.chunks()] == ["1", "1", "1"]  # the stale chunks are there
    # ... and that process's slice recorded its progress, for version 1, after the edit.
    document_service.write_index_progress(
        world.storage,
        f"{_A}/{world.pid}/{ref}",
        document_service.IndexProgress(
            state="indexing", chunks_indexed=3, section=3, offset=0, file_version=1
        ),
    )
    assert world.document().index_state == "pending"  # it says nothing about version 2

    assert world.search() == []  # and never searched: version 2 has none yet

    world.index()  # the re-index starts afresh, not from that progress, and deletes them
    assert {version for _, version in world.chunks()} == {"2"}
    assert len(world.chunks()) == world.document().chunks_total
    found = world.search()
    assert found
    assert all("oldword" not in t for t in found)


def test_a_full_backlog_leaves_the_edited_document_pending_and_the_edit_stands(
    world: _World,
) -> None:
    doc_ref, ref = world.upload()
    world.index()
    backlog = PostgresIndexBacklog(world.rls)
    for n in range(MAX_PENDING_DOCUMENTS_PER_OWNER):
        backlog.add(_A, persona_id=world.pid, conversation_id=world.conv, doc_ref=f"filler-{n}")

    result = world.edit(ref, _rewrite_all("newword", base=1))

    assert result.version.version == 2
    assert world.document().index_state == "pending"
    assert backlog.count(_A) == MAX_PENDING_DOCUMENTS_PER_OWNER
    assert not backlog.has(_A, conversation_id=world.conv, doc_ref=doc_ref)

    backlog.remove(_A, conversation_id=world.conv, doc_ref="filler-0")
    world.client.portal.call(  # type: ignore[union-attr]
        partial(
            world.scheduler.pick_up,
            owner_id=_A,
            persona_id=world.pid,
            conversation_id=world.conv,
            refs=[world.document()],
        )
    )
    assert backlog.has(_A, conversation_id=world.conv, doc_ref=doc_ref)


def test_several_edits_before_the_index_runs_make_one_re_index_of_the_last(
    world: _World,
) -> None:
    doc_ref, ref = world.upload()
    world.index()
    before = world.quota()

    world.edit(ref, _rewrite_all("midword", base=1))
    world.edit(ref, _rewrite_all("newword", base=2))
    backlog = PostgresIndexBacklog(world.rls)
    assert backlog.count(_A) == 1
    assert backlog.has(_A, conversation_id=world.conv, doc_ref=doc_ref)

    world.index()

    document = world.document()
    assert (document.file_version, document.index_state) == (3, "ready")
    assert {version for _, version in world.chunks()} == {"3"}
    assert world.quota() - before == document.chunks_total  # one re-index, of version 3
    assert all("newword" in t for t in world.search())


def test_a_document_deleted_while_its_edit_writes_is_not_brought_back(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc_ref, ref = world.upload()
    world.index()
    working_copy = f"{_A}/{world.pid}/{ref}"
    real_put = world.storage.put
    deleted: list[bool] = []

    def _delete_lands_here(key: str, data: bytes, **kwargs: Any) -> str:  # noqa: ANN401
        """The edit is past its head check and about to write: the document delete runs
        whole (its rows, then its objects), as the document route does."""
        if key == working_copy and not deleted:
            deleted.append(True)
            file_lifecycle.delete_document_files(
                rls_engine=world.rls,
                file_storage=world.storage,
                owner_id=_A,
                persona_id=world.pid,
                conversation_id=world.conv,
                doc_ref=doc_ref,
            )
            document_service.remove_document(
                file_storage=world.storage,
                owner_id=_A,
                persona_id=world.pid,
                conversation_id=world.conv,
                doc_ref=doc_ref,
                document_store=world.chunks_store(),
            )
        return str(real_put(key, data, **kwargs))

    monkeypatch.setattr(world.storage, "put", _delete_lands_here)
    world.edit(ref, _rewrite_all("newword", base=1))

    assert deleted == [True]
    assert world.document() is None  # not listed again
    prefix = f"{_A}/{world.pid}/conversations/{world.conv}/documents"
    assert [obj.key for obj in world.storage.list(prefix)] == []  # nothing it wrote is left
    assert world.chunks() == []
    with world.su.connect() as conn:
        assert conn.execute(text("SELECT count(*) FROM files")).scalar_one() == 0
    assert world.search() == []


class _SeenWaiting:
    """A fence stripe that says when someone has to wait for it."""

    def __init__(self, lock: threading.Lock, waited: threading.Event) -> None:
        self._lock, self._waited = lock, waited

    def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:  # noqa: FBT001, FBT002
        if self._lock.locked():
            self._waited.set()
        return self._lock.acquire(blocking, timeout)

    def release(self) -> None:
        self._lock.release()

    def locked(self) -> bool:
        return self._lock.locked()


def test_an_edit_landing_during_an_index_write_waits_for_it_then_clears_it(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The edit rewrites the document under the index's per-document fence: started while
    a slice holds it to write a batch, the edit waits, then deletes that batch with the
    rest of the old version. The hook proceeds when the edit is seen waiting at the fence,
    or (without the fence) when the edit has finished."""
    _, ref = world.upload()
    waited, finished = threading.Event(), threading.Event()
    monkeypatch.setattr(
        document_index,
        "_fences",
        tuple(_SeenWaiting(lock, waited) for lock in document_index._fences),
    )
    edits: list[threading.Thread] = []

    def _edit_now() -> None:
        world.edit(ref, _rewrite_all("newword", base=1))
        finished.set()

    def _during_the_first_write() -> None:
        if edits:
            return
        edits.append(threading.Thread(target=_edit_now))
        edits[0].start()
        for _ in range(600):
            if waited.is_set() or finished.is_set():
                return
            threading.Event().wait(0.05)
        pytest.fail("the edit neither waited nor finished")

    world.before_index_write = _during_the_first_write
    assert asyncio.run(world.worker.run_once(batch=1)) == 1
    world.before_index_write = None
    edits[0].join(60)

    assert finished.is_set()
    assert waited.is_set()
    assert [v for _, v in world.chunks() if v != "2"] == []  # no old-version chunk is left
    world.index()
    assert {version for _, version in world.chunks()} == {"2"}


def test_a_rolled_back_document_is_version_ks_text_again_and_reindexed(world: _World) -> None:
    from persona.files.operations import Rollback

    _, ref = world.upload()
    world.index()
    world.edit(ref, _rewrite_all("newword", base=1))
    world.index()
    service = file_edit_service_for(world.state)
    assert service is not None
    actor = FileActor(source="user", actor_id=_A, conversation_id=world.conv)
    world.client.portal.call(  # type: ignore[union-attr]
        partial(
            service.rollback,
            owner_id=_A,
            persona_id=world.pid,
            file=ref,
            rollback=Rollback(base_version=2, to_version=1),
            actor=actor,
        )
    )

    document = world.document()
    assert (document.file_version, document.index_state) == (3, "pending")
    sections = document_service.load_stored_sections(world.storage, f"{_A}/{world.pid}/{ref}")
    assert sections is not None
    assert "oldword" in sections[0].text
    world.index()
    found = world.search()
    assert found
    assert all("oldword" in t and "newword" not in t for t in found)
    assert {version for _, version in world.chunks()} == {"3"}

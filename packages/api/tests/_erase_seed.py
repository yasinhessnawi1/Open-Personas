"""A persona with something in every place an erasure has to reach, and a sibling beside it.

Shared by the erase tests. Runs on the community engine (SQLite) with a Chroma memory store and
local file storage: the legacy community edition exactly, and the same SQL the Postgres editions
run for every table here. ``memory_chunks``, the guard trigger and the graph are Postgres only and
are pinned in the integration tests.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

import psutil
from persona.audit import MemoryAuditLogger
from persona.schema.chunks import ChunkProvenance, PersonaChunk, WriteSource
from persona.stores.chroma import ChromaBackend
from persona_api.db.community import create_community_schema, make_community_engine
from persona_api.db.models import metadata
from persona_api.services import chat_service
from persona_api.storage import LocalFileStorage
from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, insert, inspect, select

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

    from persona.stores.backend import Backend
    from persona.stores.embedder import Embedder
    from sqlalchemy.engine import Connection, Engine

OWNER = "user_alice"
OTHER_OWNER = "user_bob"
PERSONA = "persona_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
SIBLING = "persona_bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
STRANGER = "persona_cccccccccccccccccccccccccccccccc"
SECRET = "the words the user said"

# Memory kinds keyed by the persona; documents are keyed by the conversation.
PERSONA_KINDS = ("identity", "self_facts", "worldview", "episodic", "episodic_gist", "core_memory")
_NOW = datetime(2026, 11, 15, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class Seeded:
    engine: Engine
    memory: Backend
    audit: MemoryAuditLogger
    storage: LocalFileStorage
    workspace_root: Path
    audit_root: Path


def _filler(column: Any) -> Any:  # noqa: ANN401 - a SQLAlchemy column
    kind = column.type
    if isinstance(kind, Boolean):
        return False
    if isinstance(kind, (Integer, Float)):
        return 0
    if isinstance(kind, DateTime):
        return _NOW
    if isinstance(kind, JSON) or column.name in {"payload", "params", "metadata", "candidate"}:
        return {}
    return "x"


def row(conn: Connection, table: str, **values: Any) -> None:  # noqa: ANN401
    """Insert one row, filling every other required column with a harmless value."""
    t = metadata.tables[table]
    full = dict(values)
    for column in t.columns:
        needs = not column.nullable and column.server_default is None and column.default is None
        if column.name not in full and needs and column.autoincrement is not True:
            full[column.name] = _filler(column)
    conn.execute(insert(t).values(**full))


def chunk(chunk_id: str) -> PersonaChunk:
    return PersonaChunk(
        id=chunk_id,
        text=f"{SECRET} {chunk_id}",
        created_at=_NOW,
        provenance=ChunkProvenance(
            source=WriteSource.USER, logical_id=f"logical-{chunk_id}", version=1, written_at=_NOW
        ),
    )


def conversation_of(persona_id: str) -> str:
    return f"conv{persona_id[-12:]}"


def _persona_rows(conn: Connection, owner: str, pid: str) -> None:
    conv = conversation_of(pid)
    task = f"task_{pid[-6:]}"
    run = f"run_{pid[-6:]}"
    schedule = f"sched_{pid[-6:]}"
    row(conn, "personas", id=pid, owner_id=owner, yaml="x: 1")
    row(conn, "conversations", id=conv, owner_id=owner, persona_id=pid, title="t", origin="chat")
    row(conn, "messages", id=f"msg_{pid[-6:]}", conversation_id=conv, role="user", content=SECRET)
    # An attached document's file, tied to its conversation as Spec FV0 stores it, and the
    # same document waiting for the index.
    row(
        conn,
        "files",
        id=f"file_{pid[-6:]}",
        owner_id=owner,
        persona_id=pid,
        conversation_id=conv,
        origin="uploaded",
        kind="pdf",
        display_name=f"{SECRET}.pdf",
        media_type="application/pdf",
        head_version=1,
        document_ref="d1",
    )
    row(
        conn,
        "file_versions",
        file_id=f"file_{pid[-6:]}",
        version=1,
        owner_id=owner,
        workspace_path="files/h/a.pdf",
        content_hash="h",
        size_bytes=1,
        source="user",
        actor=owner,
        conversation_id=conv,
        operations=[{"text": SECRET}],
    )
    row(
        conn,
        "document_index_backlog",
        owner_id=owner,
        persona_id=pid,
        conversation_id=conv,
        doc_ref="d1",
    )
    row(
        conn,
        "schedules",
        id=schedule,
        owner_id=owner,
        target_job_type="task_leg",
        one_time_at=_NOW,
        missed_fire_policy="fire-late-once",
        payload_template={"task_id": task, "subject": SECRET},
    )
    row(
        conn,
        "schedules",
        id=f"initsched:{pid}",
        owner_id=owner,
        target_job_type="initiative",
        one_time_at=_NOW,
        missed_fire_policy="fire-late-once",
    )
    row(
        conn,
        "tasks",
        id=task,
        owner_id=owner,
        persona_id=pid,
        contract_json={"subject": SECRET},
        kind="standing",
        state="active",
        conversation_id=conv,
        run_ids=[run],
        schedule_id=schedule,
    )
    row(
        conn, "runs", id=run, owner_id=owner, persona_id=pid, task="t", status="completed", steps=[]
    )
    for job_id, table, state in (
        (f"job_{pid[-6:]}", "jobs", "queued"),
        (f"arch_{pid[-6:]}", "jobs_archive", "succeeded"),
    ):
        row(
            conn,
            table,
            id=job_id,
            type="delegated_turn",
            owner_id=owner,
            payload={"conversation_id": conv, "verbatim_ask": SECRET},
            idempotency_key=job_id,
            state=state,
        )
    row(
        conn,
        "notifications",
        id=f"note_{pid[-6:]}",
        owner_id=owner,
        kind="persona_ready",
        ref_id=pid,
        level="info",
        message_key="k",
        params={},
    )
    row(
        conn,
        "initiative_notices",
        id=f"notice_{pid[-6:]}",
        owner_id=owner,
        persona_id=pid,
        opportunity_key=f"o_{pid[-6:]}",
        trigger="t",
        source="s",
        disposition="d",
        candidate={"text": SECRET},
    )
    row(
        conn,
        "initiative_declines",
        id=f"decl_{pid[-6:]}",
        owner_id=owner,
        persona_id=pid,
        opportunity_key=f"o_{pid[-6:]}",
        trigger="t",
        source="s",
    )
    row(
        conn,
        "schedule_tombstones",
        id=f"tomb_{pid[-6:]}",
        owner_id=owner,
        schedule_id="s",
        persona_id=pid,
        target_job_type="t",
        action="deleted",
        reason="r",
    )
    row(
        conn,
        "tool_audit_events",
        id=f"tool_{pid[-6:]}",
        persona_id=pid,
        tool_name="code",
        action="run",
        resource="/x",
        is_error=False,
        metadata={"code": SECRET},
    )
    row(
        conn,
        "store_audit_events",
        id=f"store_{pid[-6:]}",
        persona_id=pid,
        action="write",
        store="episodic",
        source="user",
        reason=SECRET,
        chunk_ids=["c"],
        logical_ids=["l"],
        # Review L2: a content key beside an id-like one, on the database row too.
        metadata={"to_version": "2", "verbatim_ask": SECRET},
    )
    # The graph's events ride the owner's id and name the persona as written_by (CSA-1).
    row(
        conn,
        "store_audit_events",
        id=f"graphaudit_{pid[-6:]}",
        persona_id=owner,
        action="write",
        store="knowledge_graph",
        source="persona_self",
        written_by=pid,
        reason=SECRET,
        chunk_ids=["node"],
        logical_ids=[],
        metadata={"action": "created", "workspace_path": SECRET},
    )
    # Another owner's row naming this persona's conversation: never theirs to scrub.
    row(
        conn,
        "audit_log",
        id=f"foreign_{pid[-6:]}",
        user_id=OTHER_OWNER if owner != OTHER_OWNER else OWNER,
        action="upload.create",
        target=f"{conv}/doc_x",
        metadata={"workspace_path": f"x/{SECRET}.pdf", "verbatim_ask": SECRET},
    )
    row(
        conn,
        "audit_log",
        id=f"audit_{pid[-6:]}",
        user_id=owner,
        action="delegated_turn.execute",
        target=conv,
        metadata={"persona_id": pid, "verbatim_ask": SECRET, "outcome": "done"},
    )
    # File names are content (review L3): an upload and a document upload.
    row(
        conn,
        "audit_log",
        id=f"upload_{pid[-6:]}",
        user_id=owner,
        action="upload.create",
        target=pid,
        metadata={"workspace_path": f"uploads/{SECRET}.png", "media_type": "image/png"},
    )
    row(
        conn,
        "audit_log",
        id=f"docup_{pid[-6:]}",
        user_id=owner,
        action="upload.create",
        target=f"{conv}/doc_{SECRET}",
        metadata={"workspace_path": f"conversations/{conv}/{SECRET}.pdf", "format": "pdf"},
    )
    # A refused image request (R9-396): what it says about the person's words goes.
    row(
        conn,
        "audit_log",
        id=f"refused_{pid[-6:]}",
        user_id=owner,
        action="imagegen.refused",
        target=pid,
        metadata={"category": f"about {SECRET}", "prompt_sha256": f"hash of {SECRET}"},
    )
    # D-ORCH-11-18-u: the "fine to bring this up" control's audit, on a live conversation and
    # on one already gone. Only a disclosing conversation ever gets one, so the erasures strip
    # it to its action and its time (the PR #44 review MEDIUM-2 amendment).
    for setting_id, setting_target in (
        (f"setting_{pid[-6:]}", conv),
        (f"setgone_{pid[-6:]}", f"goneconv_{pid[-6:]}"),
    ):
        row(
            conn,
            "audit_log",
            id=setting_id,
            user_id=owner,
            action="conversation.setting_changed",
            target=setting_target,
            metadata={"persona_id": pid},
        )
    trigger = f"trig_{pid[-6:]}"
    row(
        conn,
        "event_triggers",
        id=trigger,
        owner_id=owner,
        persona_id=pid,
        event_kind="message",
        filter={},
        action={},
    )
    for kind, ref in (
        ("event_trigger_dropped", trigger),
        ("run_terminal", run),
        ("schedule_fired", schedule),
    ):
        row(
            conn,
            "notifications",
            id=f"{kind}_{pid[-6:]}",
            owner_id=owner,
            kind=kind,
            ref_id=ref,
            level="info",
            message_key="k",
            params={},
        )
    _persona_disclosures(conn, owner, pid)
    persona_markers(conn, owner, pid)


def deleted_conversation_of(persona_id: str) -> str:
    """R9-303: the persona's conversation the user deletes before the erasure."""
    return f"delconv_{persona_id[-6:]}"


def persona_markers(conn: Connection, owner: str, pid: str) -> None:
    """R9-303: the synthesis markers of the persona's conversations: their ids and a count.

    One is on the live conversation, one on a conversation that
    :func:`delete_marked_conversations` deletes before any erasure. Cloud only, like the
    disclosure facts. The table has no persona column and no foreign key to the conversation,
    so only a delete that names it can reach it.
    """
    if not inspect(conn).has_table("synthesis_markers"):
        return
    gone = deleted_conversation_of(pid)
    row(conn, "conversations", id=gone, owner_id=owner, persona_id=pid, title="t", origin="chat")
    for marker, conversation, count in (
        (f"marker_{pid[-6:]}", conversation_of(pid), 4),
        (f"markergone_{pid[-6:]}", gone, 2),
    ):
        row(
            conn,
            "synthesis_markers",
            id=marker,
            owner_id=owner,
            interaction_kind="conversation",
            interaction_id=conversation,
            synthesised_up_to=count,
        )


def delete_marked_conversations(engine: Engine) -> None:
    """R9-303: delete each persona's marked conversation the way the user does, as a commit.

    Its marker must go with it: once the conversation is gone, a later persona erasure finds
    the persona's markers through the conversations that are left, and would never reach it.
    """
    if not inspect(engine).has_table("synthesis_markers"):
        return
    for pid in (PERSONA, SIBLING, STRANGER):
        chat_service.delete_conversation(
            rls_engine=engine, conversation_id=deleted_conversation_of(pid)
        )


#: When the seeded release was given (D-ORCH-11-18-u).
RELEASED_AT = datetime(2026, 11, 18, 12, 0, tzinfo=UTC)


def _persona_disclosures(conn: Connection, owner: str, pid: str) -> None:
    """R9-253's disclosure facts: one on a live conversation, one on a conversation now gone.

    Postgres editions only (the legacy SQLite build has no graph, so no such table). The second
    fact names no row that still exists, so only the persona's own cascade can remove it. The
    first carries the user's release (D-ORCH-11-18-u), so the erasures are shown to take a
    released fact with the rest.
    """
    if not inspect(conn).has_table("wellbeing_disclosures"):
        return
    row(
        conn,
        "wellbeing_disclosures",
        owner_id=owner,
        persona_id=pid,
        interaction_id=conversation_of(pid),
        disclosure_seq=2,
        released_seq=2,
        released_at=RELEASED_AT,
    )
    row(
        conn,
        "wellbeing_disclosures",
        owner_id=owner,
        persona_id=pid,
        interaction_id=f"goneconv_{pid[-6:]}",
    )


def setting_changes(engine: Engine, persona_id: str) -> list[tuple[str, str, Any]]:
    """The persona's seeded ``conversation.setting_changed`` rows: (action, target, metadata)."""
    t = metadata.tables["audit_log"]
    ids = [f"setting_{persona_id[-6:]}", f"setgone_{persona_id[-6:]}"]
    with engine.connect() as conn:
        rows = conn.execute(
            select(t.c.action, t.c.target, t.c.metadata).where(t.c.id.in_(ids)).order_by(t.c.id)
        ).all()
    return [(str(r[0]), str(r[1]), r[2]) for r in rows]


def released_facts(engine: Engine, persona_id: str) -> int:
    """How many of the persona's disclosure facts carry a release."""
    t = metadata.tables["wellbeing_disclosures"]
    with engine.connect() as conn:
        rows = conn.execute(
            select(t.c.interaction_id).where(
                t.c.persona_id == persona_id, t.c.released_seq.isnot(None)
            )
        ).all()
    return len(rows)


def _persona_memory(memory: Backend, pid: str) -> None:
    for kind in PERSONA_KINDS:
        memory.upsert(persona_id=pid, store_kind=kind, chunks=[chunk(f"{pid[-6:]}-{kind}")])
    memory.upsert(
        persona_id=conversation_of(pid), store_kind="document", chunks=[chunk(f"{pid[-6:]}-doc")]
    )


def _persona_files(seeded: Seeded, owner: str, pid: str) -> None:
    seeded.storage.put(f"{owner}/{pid}/uploads/a.png", SECRET.encode())
    local_only = seeded.workspace_root / owner / pid / "sandbox"
    local_only.mkdir(parents=True, exist_ok=True)
    (local_only / "out.txt").write_text(SECRET, encoding="utf-8")
    (seeded.audit_root / f"{pid}.jsonl").write_text(
        json.dumps(
            {
                "persona_id": pid,
                "chunk_ids": ["c"],
                "reason": SECRET,
                # R9-291: a content key in the kept log's metadata, beside an id-like one.
                "metadata": {"verbatim_ask": SECRET, "to_version": "2"},
            }
        )
        + "\n",
        encoding="utf-8",
    )
    with (seeded.audit_root / f"{owner}.jsonl").open("a", encoding="utf-8") as graph_log:
        graph_log.write(
            json.dumps(
                {
                    "persona_id": owner,
                    "written_by": pid,
                    "chunk_ids": ["n"],
                    "reason": SECRET,
                    "metadata": {"action": "created", "workspace_path": SECRET},
                }
            )
            + "\n"
        )
    (seeded.audit_root / f"{pid}.tools.jsonl").write_text(json.dumps({"code": SECRET}), "utf-8")


def seed_into(engine: Engine, memory: Backend, tmp_path: Path) -> Seeded:
    """Seed the three personas into ``engine`` and ``memory``, with files under ``tmp_path``."""
    workspace_root = tmp_path / "workspace"
    audit_root = tmp_path / "audit"
    workspace_root.mkdir()
    audit_root.mkdir()
    seeded = Seeded(
        engine=engine,
        memory=memory,
        audit=MemoryAuditLogger(),
        storage=LocalFileStorage(workspace_root),
        workspace_root=workspace_root,
        audit_root=audit_root,
    )
    with engine.begin() as conn:
        row(conn, "users", id=OWNER, email="alice@x.test")
        row(conn, "users", id=OTHER_OWNER, email="bob@x.test")
        _persona_rows(conn, OWNER, PERSONA)
        _persona_rows(conn, OWNER, SIBLING)
        _persona_rows(conn, OTHER_OWNER, STRANGER)
    delete_marked_conversations(engine)
    for owner, pid in ((OWNER, PERSONA), (OWNER, SIBLING), (OTHER_OWNER, STRANGER)):
        _persona_memory(seeded.memory, pid)
        _persona_files(seeded, owner, pid)
    return seeded


def open_files_under(root: Path) -> list[str]:
    """Files under ``root`` this process still holds open (a leak on Windows, R9-284).

    psutil lists the process's open files, but on the GitHub Windows runner the listing itself
    is refused (``AccessDenied`` from a handle under ``C:\\$Extend``). Then the guard falls back to
    :func:`files_held_open_under`, which finds the same leak another way; it never just passes.
    """
    try:
        listed = psutil.Process().open_files()
    except (psutil.AccessDenied, PermissionError):
        return files_held_open_under(root)
    prefix = str(root.resolve()).lower()
    return sorted(f.path for f in listed if f.path.lower().startswith(prefix))


_PROBE = ".leakprobe"


def files_held_open_under(root: Path) -> list[str]:
    """Files under ``root`` that cannot be renamed: on Windows, the ones a handle holds open.

    Python, SQLite and Chroma's index files open without ``FILE_SHARE_DELETE``, so Windows
    refuses to rename a file while any of them holds it, and allows it once it is closed. Each
    file is renamed and renamed back. Only meaningful on Windows (POSIX renames open files), which
    is the only place psutil's listing has been refused.
    """
    held: list[str] = []
    for path in sorted(p for p in root.rglob("*") if p.is_file() and p.suffix != _PROBE):
        probe = path.with_name(path.name + _PROBE)
        try:
            path.rename(probe)
        except PermissionError:
            held.append(str(path))
            continue
        probe.rename(path)
    return held


@contextmanager
def legacy_edition(
    tmp_path: Path, embedder: Embedder, templates: SeedTemplates | None = None
) -> Iterator[Seeded]:
    """A seeded legacy edition that gives back every file it opened.

    Chroma's persistent client keeps each collection's segment files open until it is closed,
    and a SQLite engine keeps its pooled connection. Never closed, a few dozen tests of them
    reached Windows' 512 open-file limit and failed unrelated tests that ran later. The exit
    asserts nothing under ``tmp_path`` is still open.

    With ``templates`` (the ``erase_templates`` fixture) the seed is a copy of one built once
    per session, the same files a fresh :func:`seed` makes (R9-312); without, it is built here.
    """
    seeded = seed(tmp_path, embedder) if templates is None else templates.seeded(tmp_path, embedder)
    try:
        yield seeded
    finally:
        assert isinstance(seeded.memory, ChromaBackend)
        seeded.memory.close()
        seeded.engine.dispose()
        leaked = open_files_under(tmp_path)
        assert leaked == [], f"the erase seed left files open: {leaked[:5]}"


def seed(tmp_path: Path, embedder: Embedder) -> Seeded:
    """The legacy community edition: SQLite and Chroma. Prefer :func:`legacy_edition`."""
    engine = make_community_engine(tmp_path / "community.db")
    create_community_schema(engine)
    memory = ChromaBackend(persist_path=tmp_path / "chroma", embedder=embedder)
    return seed_into(engine, memory, tmp_path)


class SeedTemplates:
    """The community schema and the erase seed, each built once per test session (R9-312).

    Building the schema is a few hundred DDL statements that SQLite commits one at a time (about
    1.5 s on Windows), and seeding the rows and Chroma's collections takes as long again. Every
    erase test paid both. Here each is built once into a folder of its own, closed, and made
    read-only, and every test gets a byte copy under its own ``tmp_path``: the same SQLite file,
    Chroma folder, workspace and audit logs a fresh build makes, as real files.

    A template is never opened again once built, and its files are read-only, so a write to one
    fails loudly instead of reaching the next test. Copies are written with fresh modification
    times, as a fresh build's files have, because the audit sweep reads a log's age.
    """

    def __init__(self, root: Path) -> None:
        self._root = root
        self._schema: Path | None = None
        self._seeds: dict[tuple[str, str, str, int], Path] = {}

    def community_engine(self, tmp_path: Path) -> Engine:
        """A community engine on a copy of the empty, up to date schema."""
        target = tmp_path / "community.db"
        shutil.copyfile(self._schema_db(), target)
        return make_community_engine(target)

    def seeded(self, tmp_path: Path, embedder: Embedder) -> Seeded:
        """What :func:`seed` returns, from a copy of the seed this embedder built."""
        shutil.copytree(
            self._seed_tree(embedder), tmp_path, copy_function=shutil.copyfile, dirs_exist_ok=True
        )
        workspace_root = tmp_path / "workspace"
        return Seeded(
            engine=make_community_engine(tmp_path / "community.db"),
            memory=ChromaBackend(persist_path=tmp_path / "chroma", embedder=embedder),
            audit=MemoryAuditLogger(),
            storage=LocalFileStorage(workspace_root),
            workspace_root=workspace_root,
            audit_root=tmp_path / "audit",
        )

    def fingerprint(self) -> dict[str, str]:
        """Every template file built so far, by path, as its SHA-256 and whether it is writable."""
        return {
            str(path.relative_to(self._root)): (
                hashlib.sha256(path.read_bytes()).hexdigest()
                + (" writable" if os.access(path, os.W_OK) else " read-only")
            )
            for path in sorted(self._root.rglob("*"))
            if path.is_file()
        }

    # Each build goes into a fresh folder and closes what it opened even when it fails, so a
    # failed build is retried by the next test and shows its own error there, not a collision
    # with the half-built folder it left.

    def _schema_db(self) -> Path:
        if self._schema is None:
            folder = Path(tempfile.mkdtemp(prefix="schema-", dir=self._root))
            engine = make_community_engine(folder / "community.db")
            try:
                create_community_schema(engine)
            finally:
                engine.dispose()
            self._schema = _frozen(folder) / "community.db"
        return self._schema

    def _seed_tree(self, embedder: Embedder) -> Path:
        # The vectors are the embedder's, so each kind of embedder gets a seed of its own.
        kind = type(embedder)
        key = (kind.__module__, kind.__qualname__, embedder.model_name, embedder.dimension)
        if key not in self._seeds:
            folder = Path(tempfile.mkdtemp(prefix="seed-", dir=self._root))
            engine = make_community_engine(folder / "community.db")
            try:
                create_community_schema(engine)
                memory = ChromaBackend(persist_path=folder / "chroma", embedder=embedder)
                try:
                    seed_into(engine, memory, folder)
                finally:
                    memory.close()
            finally:
                engine.dispose()
            self._seeds[key] = _frozen(folder)
        return self._seeds[key]


def _frozen(folder: Path) -> Path:
    """Make every file under ``folder`` read-only, once nothing holds any of them open."""
    leaked = open_files_under(folder)
    assert leaked == [], f"a template was left open: {leaked[:5]}"
    for path in folder.rglob("*"):
        if path.is_file():
            path.chmod(stat.S_IREAD)
    return folder


def ids_naming(engine: Engine, table: str, value: str) -> list[str]:
    """Rows of ``table`` where any column holds ``value`` or JSON that contains it."""
    t = metadata.tables[table]
    with engine.connect() as conn:
        rows = conn.execute(select(t)).mappings().all()
    return sorted(
        str(r["id"]) if "id" in r else str(r)
        for r in rows
        if any(
            value in (json.dumps(v) if isinstance(v, (dict, list)) else str(v)) for v in r.values()
        )
    )


# --- what the erasure does with every place a persona can be named (review L5) ---------------
#
# Derived from the live schema by the tests (the SQLite inspector here, information_schema on
# Postgres), so a new table with a persona column, or a new JSON column, fails until it is
# given a line below: a decision, not an accident.

PERSONA_TABLES: dict[str, str] = {
    "personas": "the row step",
    "memory_chunks": "the memory step, through the store doors",
    "initiative_notices": "the rows step",
    "tool_audit_events": "the rows step (the tool audit goes, by the ruling)",
    "initiative_declines": "kept, persona nulled: the owner's intent",
    "schedule_tombstones": "kept, persona nulled: the owner's intent",
    "store_audit_events": "kept by the ruling: ids and labels",
    "erasures": "the ledger itself",
    # Gone by the personas foreign key cascade at the row step.
    "approval_proposals": "cascade",
    "cadence_counters": "cascade",
    "calls": "cascade",
    "connector_channels": "pointer cleared by delete_persona_row",
    "connector_conversations": "cascade",
    "conversations": "cascade",
    "deferred_digest": "cascade",
    "event_triggers": "cascade, ids captured for their notifications",
    "persona_mcp_assignments": "cascade",
    "runs": "cascade",
    "skill_consents": "cascade",
    "suspended_personas": "cascade",
    "tasks": "cascade",
    # R9-253: the disclosure fact outlives its node and its conversation, never its persona.
    "wellbeing_disclosures": "cascade",
    # R9-311: the forgotten-conversation mark, read by the memory owner guard.
    "forgotten_conversations": "cascade",
    # Spec FV0. The backlog has no foreign key to the persona.
    "files": "delete_persona_row, before the cascade reaches their conversation",
    "document_index_backlog": "delete_persona_row, and late_writes",
    # Shared personas: the shares step closes a share and its copies before the row can go.
    "persona_shares": "the shares step",
    # R9-303: no persona column, so the schema scan cannot find it; named here by hand. Its
    # rows are keyed by conversation id: a conversation's delete takes its marker, the row step
    # deletes those of the persona's conversations in the transaction that deletes the row,
    # before the cascade takes them, and late_writes again by the captured ids.
    "synthesis_markers": "a conversation delete, the row step and late_writes",
}

JSON_COLUMNS: dict[str, str] = {
    # Searched for the persona's ids.
    "jobs.payload": "fence and rows steps: jobs naming the persona go",
    "jobs_archive.payload": "rows step: archived jobs naming the persona go",
    "schedules.payload_template": "fence step: schedules naming the persona go",
    "audit_log.metadata": "rows step: content keys removed, rows kept",
    "graph_nodes.provenance": "graph step",
    "graph_node_versions.provenance": "graph step",
    "graph_edges.provenance": "graph step",
    "graph_entities.provenance": "graph step",
    # The row goes, with whatever its JSON holds.
    "graph_nodes.metadata": "graph step deletes the row, or keeps the user's node",
    "graph_node_versions.metadata": "graph step deletes the row, or keeps the user's node",
    "graph_entities.aliases": "graph step deletes the entity, or keeps a shared one",
    "memory_chunks.metadata": "memory step",
    "initiative_notices.candidate": "rows step",
    "notifications.params": "rows step, by ref_id",
    "tool_audit_events.metadata": "rows step",
    "messages.tool_calls": "cascade",
    "messages.channel": "cascade",
    "messages.images": "cascade",
    "messages.stream_events": "cascade",
    "tasks.contract_json": "cascade",
    "tasks.run_ids": "cascade",
    "runs.steps": "cascade",
    "task_checkpoints.checkpoint_json": "cascade",
    "approval_proposals.arguments_json": "cascade",
    "approval_proposals.categories_json": "cascade",
    "approval_decisions.edited_arguments_json": "cascade",
    "event_triggers.filter": "cascade",
    "event_triggers.action": "cascade",
    "file_versions.operations": "cascade, with the file",
    # Kept: ids, labels and counts, or not about a persona.
    "store_audit_events.chunk_ids": "kept by the ruling",
    "store_audit_events.logical_ids": "kept by the ruling",
    "store_audit_events.metadata": "kept by the ruling",
    "schedule_tombstones.reason": "kept: the owner's intent",
    "erasures.captured": "the ledger itself",
    "erasures.counts": "the ledger itself",
    "credit_transactions.taken_from": "numbers, a day and ids of the packs the credits came from",
    "user_mcp_servers.discovered_tools": "the user's, not a persona's",
}


def uncovered(persona_tables: Iterable[str], json_columns: Iterable[str]) -> list[str]:
    """Every table with a persona column and every JSON column the erasure has no line for."""
    return sorted(
        {*(t for t in persona_tables if t not in PERSONA_TABLES)}
        | {c for c in json_columns if c not in JSON_COLUMNS}
    )

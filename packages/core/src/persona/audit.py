"""Append-only audit log of every store mutation.

Separate from the app log (``persona.logging``). The app log is for humans
debugging; the audit log is the durable record of *who did what, when, why*.
Every store mutation (``write``, ``delete``, ``remove_documents``,
``rollback``) emits exactly one :class:`AuditEvent` via an injected
:class:`AuditLogger`. Per D-01-6 the default backend is
:class:`JSONLAuditLogger`, one file per persona at
``<audit_root>/<persona_id>.jsonl``.

The Postgres-backed audit log in spec 07 swaps in behind this protocol.
"""

from __future__ import annotations

import json
import os
import threading
from contextlib import contextmanager
from datetime import datetime  # noqa: TC003 — Pydantic needs runtime access
from enum import StrEnum
from pathlib import Path  # noqa: TC003 — used at runtime by JSONLAuditLogger
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from persona.errors import AuditWriteError
from persona.schema.chunks import WriteSource  # noqa: TC001 — Pydantic needs runtime access

if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

__all__ = [
    "AuditAction",
    "AuditEvent",
    "AuditLogger",
    "JSONLAuditLogger",
    "MemoryAuditLogger",
    "StoreKind",
    "jsonl_file_lock",
]

# The four original typed stores (Spec 01) + episodic_gist (K8's pyramid
# summaries — persisted through the SAME episodic-family write path, not its
# own TypedStore subclass) + core_memory (Spec K9 T7 — the K9-D-10
# always-in-context block; a FIFTH TypedStore subclass,
# persona.stores.core_memory.CoreMemoryStore — R9-031: this Literal drifted
# from that class's STORE_KIND, so every real write — a background core-block
# refresh — crashed at TypedStore._emit_audit with a pydantic literal_error;
# fail-soft at the caller masked it into "core memory silently never
# updates") + the user-scoped knowledge graph (Spec K0 T8 — additive: every
# graph mutation emits exactly one AuditEvent through this same port; existing
# stores are unaffected) + the skill-injection event sentinel (Spec S1 T4 —
# skill injection is not a store mutation, so ``"skill"`` is the honest
# non-store ``store`` value, additive like ``knowledge_graph``) + the voice
# session lifecycle (R9-184: the same non-store sentinel shape as ``"skill"``:
# a voice call being created, going active and ending is not a store mutation,
# but it IS something the durable record has to carry, and the voice runtime
# already writes every spoken turn through this very port).
StoreKind = Literal[
    "identity",
    "self_facts",
    "worldview",
    "episodic",
    "episodic_gist",
    "core_memory",
    "knowledge_graph",
    "skill",
    "voice_session",
]


class AuditAction(StrEnum):
    """The mutating actions a store may perform, plus the Spec S1 skill events.

    A rejected store mutation does NOT produce an audit event — rejections are
    surfaced via ``persona.logging`` instead. Skill events (Spec S1, S1-D-7) are
    the exception: a skill *injection* is audited, and a consent *refusal* is
    audited too, because a blocked injection of an untrusted skill is itself a
    security signal worth the durable trail. The three voice session lifecycle
    actions (R9-184) are the second exception, on the same reasoning: the voice
    runtime already writes every spoken turn through this port, so the call that
    carried those turns belongs on the same record. Their producer is
    ``persona_voice.session.lifecycle_audit.SessionLifecycleAuditor``.
    """

    WRITE = "write"
    DELETE = "delete"
    REMOVE_DOCUMENTS = "remove_documents"
    ROLLBACK = "rollback"
    # Spec K8 (K8-D-5): one event per batched reinforcement (the per-turn
    # strength++/clock-reset over the recalled episodic id-set).
    REINFORCE = "reinforce"
    # Spec S1 (S1-D-7): one event per skill injection; one per consent refusal.
    SKILL_INJECTED = "skill_injected"
    SKILL_REFUSED = "skill_refused"
    # R9-184: the three voice session lifecycle events, one row each. Values
    # mirror ``persona_voice.session.state_machine.SessionLifecycleEvent``
    # verbatim, so the wire format is the same string on both sides of the seam
    # and an operator greps one vocabulary rather than two.
    SESSION_CREATED = "session_created"
    SESSION_ACTIVE = "session_active"
    SESSION_ENDED = "session_ended"
    # Spec K13 (D-K13-16): a chain repair, run by an operator through ``persona repair``.
    # Its own action rather than a write, because it changes no content: it puts a version
    # pointer back where the version numbers say it belongs, and the ledger should not call
    # that a write. The new value needs no migration -- ``store_audit_events.action`` is plain
    # TEXT with no CHECK constraint, which is how the skill and voice actions above arrived.
    REPAIR = "repair"
    # R9-390: the owner took a fact or view out of the persona's text, so it is no longer
    # current. Nothing is deleted. Plain TEXT in the database too, so no migration.
    RETIRE = "retire"


class AuditEvent(BaseModel):
    """One row in the audit log.

    Attributes:
        timestamp: UTC-aware datetime at which the mutation succeeded.
        persona_id: The persona affected.
        action: Which mutation kind.
        store: Which store kind.
        source: Which of the three update sources produced the write
            (``system``/``user``/``persona_self``). For non-write actions
            (delete, rollback), this records who initiated the action.
        written_by: Free-form actor identifier (user id, ``"system"``,
            ``"frontier:claude-sonnet-4-6"``).
        reason: Short free-text rationale. Required for persona_self writes
            (enforced by the store, not here).
        chunk_ids: IDs of the chunks touched by this action. For deletes
            and remove_documents, the ids removed. For writes and rollbacks,
            the new chunk ids appended.
        logical_ids: Logical ids touched by this action. Often empty for
            delete operations.
        metadata: Action-specific extras (e.g., ``{"to_version": "3"}`` on
            rollback). Always stringified for JSONL round-trip.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    timestamp: datetime
    persona_id: str
    action: AuditAction
    store: StoreKind
    source: WriteSource
    written_by: str | None = None
    reason: str | None = None
    chunk_ids: list[str] = Field(default_factory=list)
    logical_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, str] = Field(default_factory=dict)

    @field_validator("timestamp", mode="after")
    @classmethod
    def _timestamp_must_be_tz_aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            msg = "naive datetime not allowed on AuditEvent.timestamp"
            raise ValueError(msg)
        return value


@runtime_checkable
class AuditLogger(Protocol):
    """The audit-log port.

    Two implementations ship in spec 01: :class:`JSONLAuditLogger` (the
    production default) and :class:`MemoryAuditLogger` (test fixtures).
    Spec 07 will add a Postgres-backed implementation.
    """

    def emit(self, event: AuditEvent) -> None:
        """Record an event durably. Must be safe to call from multiple threads."""
        ...

    def read(
        self,
        persona_id: str,
        *,
        since: datetime | None = None,
        action: AuditAction | None = None,
        source: WriteSource | None = None,
        store: StoreKind | None = None,
    ) -> list[AuditEvent]:
        """Return events for ``persona_id``, filtered by the optional criteria.

        Filters AND together. Missing persona log → empty list, not an error.
        """
        ...


_FILE_LOCKS: dict[str, threading.Lock] = {}
_FILE_LOCKS_GUARD = threading.Lock()


@contextmanager
def jsonl_file_lock(path: Path) -> Iterator[None]:
    """Hold one audit log file against every writer in this process (R9-284 review M-2).

    The appends of every :class:`JSONLAuditLogger` and an erasure's rewrite of the same file
    take the same lock, so a rewrite (read, compare, replace) can never lose an append.
    """
    key = os.path.normcase(str(path.absolute()))
    with _FILE_LOCKS_GUARD:
        lock = _FILE_LOCKS.setdefault(key, threading.Lock())
    with lock:
        yield


class JSONLAuditLogger:
    """Default audit logger: one JSONL file per persona.

    Append-only on every emit. ``read`` streams the file and filters in
    memory — fine at persona scale (tens of writes per day). No rotation
    in v0.1; the Postgres backend (spec 07) replaces this for the hosted
    service.

    Args:
        root: Directory containing per-persona JSONL files. Created on first
            write. Per D-01-6 the conventional location is
            ``<PERSONA_CHROMA_PATH>/audit/``.
    """

    def __init__(self, root: Path) -> None:
        self._root = root

    def _path(self, persona_id: str) -> Path:
        # The id becomes a file name, so it must be one name: ``../x`` would write and read
        # beside the audit folder instead of in it. Imported here because ``persona.tools``
        # imports this module.
        from persona.tools._sandbox import require_path_segment  # noqa: PLC0415

        return self._root / f"{require_path_segment(persona_id, what='persona id')}.jsonl"

    def emit(self, event: AuditEvent) -> None:
        """Append ``event`` to its persona's log file.

        Concurrent calls are serialised behind a process-local lock; the
        write itself is one ``write()`` call per line, which POSIX makes
        atomic for short payloads. Multi-process safety lands with the
        Postgres backend (spec 07).
        """
        try:
            self._root.mkdir(parents=True, exist_ok=True)
            payload = event.model_dump_json()
            path = self._path(event.persona_id)
            with jsonl_file_lock(path), path.open("a", encoding="utf-8") as f:
                f.write(payload)
                f.write("\n")
        except OSError as exc:
            raise AuditWriteError(
                "failed to append audit event",
                context={"persona_id": event.persona_id, "reason": str(exc)[:120]},
            ) from exc

    def read(
        self,
        persona_id: str,
        *,
        since: datetime | None = None,
        action: AuditAction | None = None,
        source: WriteSource | None = None,
        store: StoreKind | None = None,
    ) -> list[AuditEvent]:
        path = self._path(persona_id)
        if not path.exists():
            return []
        events: list[AuditEvent] = []
        # We deliberately do NOT hold the lock during a long read; the lock
        # guards short appends. A concurrent append after we start reading
        # may be missed by *this* read but does not corrupt earlier records
        # (JSONL is line-oriented and appends are atomic for our payload sizes).
        with path.open("r", encoding="utf-8") as f:
            for line_no, raw in enumerate(f, start=1):
                line = raw.strip()
                if not line:
                    continue
                try:
                    event = AuditEvent.model_validate_json(line)
                except ValidationError:
                    # Corrupt line: skip rather than crash. Logging an
                    # operational warning would create a circular dep with
                    # `persona.logging`; the JSONL file itself is the
                    # forensic record. The line number lets a human find it.
                    _ = line_no
                    continue
                events.append(event)
        return _filter_events(events, since=since, action=action, source=source, store=store)


class MemoryAuditLogger:
    """In-memory audit logger for tests.

    Holds events in a list; the test fixture
    ``packages/core/tests/conftest.py::memory_audit_logger`` exposes it.
    """

    def __init__(self) -> None:
        self._events: list[AuditEvent] = []
        self._lock = threading.Lock()

    @property
    def events(self) -> list[AuditEvent]:
        """A snapshot copy of the recorded events."""
        with self._lock:
            return list(self._events)

    def emit(self, event: AuditEvent) -> None:
        with self._lock:
            self._events.append(event)

    def read(
        self,
        persona_id: str,
        *,
        since: datetime | None = None,
        action: AuditAction | None = None,
        source: WriteSource | None = None,
        store: StoreKind | None = None,
    ) -> list[AuditEvent]:
        with self._lock:
            scoped = [e for e in self._events if e.persona_id == persona_id]
        return _filter_events(scoped, since=since, action=action, source=source, store=store)


def _filter_events(
    events: Iterable[AuditEvent],
    *,
    since: datetime | None,
    action: AuditAction | None,
    source: WriteSource | None,
    store: StoreKind | None,
) -> list[AuditEvent]:
    """Shared filter logic for the two AuditLogger implementations."""
    if since is not None and since.tzinfo is None:
        msg = "since must be tz-aware"
        raise ValueError(msg)
    return [
        e
        for e in events
        if (since is None or e.timestamp >= since)
        and (action is None or e.action == action)
        and (source is None or e.source == source)
        and (store is None or e.store == store)
    ]


# `json` is imported for downstream readers that want to parse the JSONL
# format manually; we don't currently use it directly in this module but
# keeping the import documents the format intent.
_ = json

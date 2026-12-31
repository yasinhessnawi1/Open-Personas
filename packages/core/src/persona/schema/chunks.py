"""Chunk primitives shared by every memory store.

A :class:`PersonaChunk` is the atomic unit of typed memory. Every chunk
carries enough metadata to be self-describing across the version chain
(:class:`ChunkProvenance`) and to detect tampering (the SHA-256 ``content_hash``
computed at construction time).

The :class:`WriteSource` enum tags every store mutation with its origin so
the per-store policy table can decide and the audit log can record. See
``docs/specs/spec_01/spec_01_core.md`` §5.4 and D-01-12.
"""

from __future__ import annotations

import hashlib
import secrets
import time
import uuid
from datetime import UTC, datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from persona.errors import ChunkIntegrityError

__all__ = [
    "BOOKKEEPING_METADATA_KEYS",
    "CHUNK_ID_INDEX_WIDTH",
    "PAYLOAD_METADATA_KEYS",
    "ChunkProvenance",
    "PersonaChunk",
    "WriteSource",
    "authored_chunk_id",
    "id_shows_content",
    "make_chunk_id",
    "mint_chunk_id",
    "verify_content_hash",
    "version_chunk_id",
]

# Persona-RAG convention (D-01-2): 4-digit zero-padded index per store.
# Lexicographic sort matches insertion order up to 10,000 chunks per store.
CHUNK_ID_INDEX_WIDTH: int = 4

# How much of the sha256 a version id carries (64 bits). It only has to separate two saves of
# one version of one chain, and the id is read in logs.
_VERSION_ID_HASH_CHARS: int = 16

# --- what a chunk's metadata means (Spec K13, T4, D-K13-12) ------------------------------
#
# ``metadata`` is an untyped bag of strings, and two different things live in it. Most keys
# DESCRIBE the text they sit beside: how important it is, how confident we are, which run
# produced it. Some keys are how another part of the system FINDS or GATES that row, and
# those are not part of the memory at all, they are bookkeeping about where it sits.
#
# The difference only becomes visible at a rollback. Rolling back copies an older version's
# text forward as a new current version, and copying its bookkeeping forward with it takes a
# stamp back in time: a conversation id that a delete keys on, pointing at a conversation
# that may be gone; a session id that a cooldown gate reads, reviving a session that ended.
#
# The rule, so this is decidable by someone who was not here:
#
#   A key is BOOKKEEPING when another subsystem uses it as a key to FIND, DELETE or GATE the
#   chunk. Everything else is payload and travels with the text it describes.
#
# Both sets are enforced, not just documented: ``test_metadata_register.py`` walks every
# place in ``packages/*/src`` that puts a key into chunk metadata and fails on any key that
# is in neither set. Adding a stamp site without classifying its key breaks the build, which
# is the point (§6b: a rule in a doc names the code that enforces it).

#: Keys another subsystem looks a chunk UP by. A rollback must not carry these.
BOOKKEEPING_METADATA_KEYS: frozenset[str] = frozenset(
    {
        # The conversation-delete cascade matches episodic chunks on this
        # (``chat_service.delete_conversation``), so it is how a row is FOUND.
        "conversation_id",
        # ``persona.autonomy`` gates the next autonomy change on the head's session
        # (``_enforce_cooldown``), so it is how a write is GATED.
        "session_id",
        # Retrieval reads an edited document's chunks by its file version (Spec FV0 T11,
        # ``document_service.build_document_context``), so it is how a chunk is FOUND.
        "file_version",
    }
)

#: Keys that describe the text. A rollback carries these, because they belong to it.
#:
#: Read by the guard test rather than by runtime code, and that is its job: the strip in
#: ``rollback`` only needs the bookkeeping set, but without this one there would be a gap for
#: an unclassified key to sit in unnoticed, which is the whole failure this register exists
#: to stop. It is a declaration, not a switch.
PAYLOAD_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "autonomy_level",  # what the persona chose; the fact itself
        "confidence",  # how sure the claim is (the self_facts write gate reads it)
        "domain",  # which area a worldview claim is about
        "epistemic",  # fact / belief / hypothesis / contested
        "importance",  # episodic weight; the lifecycle pin threshold reads it
        "kind",  # e.g. a compacted history summary
        "milestone",  # which task milestone this note records
        "modality",  # the memory arrived by voice rather than text
        "originated",  # the assistant spoke first
        "page",  # document chunks: where in the document
        "run_id",  # which agentic run produced this text
        "section",
        "sheet",
        "source",  # agentic_run / task_milestone / claude_connector, read in stores/engine.py
        "source_ids",  # the raw chunks a core-memory block was distilled from
        "status",  # how that run ended
        "steps",  # how many steps it took
        "task",  # what the run was asked to do
        "task_id",  # which task this milestone belongs to
        "tool",  # which tool a consent grant covers
        "tools_used",  # which tools the run called
        "valid_time",  # when a worldview claim held
    }
)


class WriteSource(StrEnum):
    """The three sources of a store mutation.

    See spec §4.3 (architecture) and §5.2 (spec 01) for the per-store policy
    table that maps each source to allow/reject decisions.

    Values:
        SYSTEM: Runtime/platform automatic writes (episodic write-back,
            consolidation, schema-evolution migrations). The default for the
            store ``write()`` method.
        USER: Explicit owner edits via CLI/API/UI.
        PERSONA_SELF: The persona itself deciding during a conversation/task
            that a value within an existing field should be recorded or
            revised. Never used to add new fields.
    """

    SYSTEM = "system"
    USER = "user"
    PERSONA_SELF = "persona_self"


def make_chunk_id(persona_id: str, store_kind: str, index: int) -> str:
    """Build a deterministic chunk identifier.

    Carries forward the Persona-RAG convention (D-01-2). Format::

        {persona_id}::{store_kind}::{index:04d}

    Args:
        persona_id: The persona's stable identifier.
        store_kind: One of ``identity``, ``self_facts``, ``worldview``,
            ``episodic``.
        index: Zero-based position of the chunk in its store. Must be
            non-negative and fit in 4 decimal digits when padded.

    Returns:
        A string identifier that sorts lexicographically in insertion order.

    Raises:
        ValueError: If ``index`` is negative.
    """
    if index < 0:
        msg = f"chunk index must be non-negative; got {index!r}"
        raise ValueError(msg)
    return f"{persona_id}::{store_kind}::{index:0{CHUNK_ID_INDEX_WIDTH}d}"


def _uuid7() -> uuid.UUID:
    """A UUIDv7 (RFC 9562): 48-bit unix-ms timestamp + 74 random bits.

    Python 3.11 has no ``uuid.uuid7``; this is the standard construction
    (time-ordered among v7 ids, collision-free without coordination). Written
    in-repo per the dependency-minimisation rule (~15 lines beats a package).
    """
    ts_ms = time.time_ns() // 1_000_000
    value = (ts_ms & 0xFFFF_FFFF_FFFF) << 80
    value |= 0x7 << 76  # version 7
    value |= secrets.randbits(12) << 64  # rand_a
    value |= 0b10 << 62  # RFC 4122 variant
    value |= secrets.randbits(62)  # rand_b
    return uuid.UUID(int=value)


def mint_chunk_id(persona_id: str, store_kind: str) -> str:
    """Mint a race-free, time-ordered chunk identifier (Spec K8, K8-D-6).

    Format ``{persona_id}::{store_kind}::{uuidv7}``. Replaces the count-derived
    :func:`make_chunk_id` on the episodic write path: the count index raced
    under concurrent writers (chat + voice) and its 4-digit padding broke
    lexicographic order past 9999. Old-format ids remain valid forever — no
    reader may assume either format; insertion-order consumers sort by
    ``(created_at, id)``, never by bare id.
    """
    return f"{persona_id}::{store_kind}::{_uuid7()}"


def version_chunk_id(
    persona_id: str, store_kind: str, logical_id: str, version: int, content_hash: str
) -> str:
    """The physical id of version ``version`` of a chain, when a caller reused an older id.

    Deterministic on purpose, where :func:`mint_chunk_id` is random on purpose. A persona save
    writes every changed chunk under its stable id, so the store has to give that update a new
    one. Two racing identical saves must collapse through ``ON CONFLICT (id)``, because neither
    of them is wrong and a chain with two heads at one version refuses every later save. Two
    racing DIFFERENT saves must not, because that would be an update nobody could ever see, so
    the content is in the id and they reach the head index as two rows.

    Every part is load-bearing. ``id`` is the primary key of the whole table, and a logical id
    is only unique inside one persona, so the persona and kind are here. Content repeats (a fact
    edited from A to B and back), so the version is here, or the new row would land on the old.
    """
    digest = content_hash[:_VERSION_ID_HASH_CHARS]
    return f"{persona_id}::{store_kind}::{logical_id}::v{version:04d}::{digest}"


def authored_chunk_id(persona_id: str, store_kind: str, content_hash: str, attempt: int = 0) -> str:
    """The id of a fact or view added to a persona that already has some (R9-390).

    Named by content, so two identical saves make one row and two different ones make two.
    ``attempt`` separates a new entry from an older chain that began with the same content and
    has moved on since.
    """
    suffix = f"::{attempt}" if attempt else ""
    return f"{persona_id}::{store_kind}::{content_hash[:_VERSION_ID_HASH_CHARS]}{suffix}"


def id_shows_content(chunk_id: str) -> bool:
    """Whether a part of ``chunk_id`` is a hash of the content (see the two functions above).

    Such an id must not be kept anywhere that outlives the chunk: a short text can be guessed
    from its hash.
    """
    return any(
        len(part) == _VERSION_ID_HASH_CHARS and set(part) <= set("0123456789abcdef")
        for part in chunk_id.split("::")
    )


def _ensure_utc(value: datetime) -> datetime:
    """Reject naive datetimes; pass tz-aware datetimes through.

    Convert non-UTC offsets to UTC so all stored timestamps share a frame.
    Spec §11.4: tz-aware UTC, always.
    """
    if value.tzinfo is None:
        msg = (
            "naive datetime not allowed; use datetime.now(timezone.utc) "
            "or attach a tzinfo (see spec_01_core.md §11.4)"
        )
        raise ValueError(msg)
    return value.astimezone(UTC)


class ChunkProvenance(BaseModel):
    """Audit metadata attached to every mutable-store chunk.

    Identity-store chunks do not carry provenance because identity is
    immutable at runtime (changes require editing the YAML and reloading).
    The other three stores use provenance to walk the version chain and to
    decide per-source policy.

    Attributes:
        source: Which of the three update sources produced this chunk.
        logical_id: Stable identifier grouping all versions of "the same
            fact." On a chunk's first write this equals its ``id``; later
            versions share the same ``logical_id`` but have distinct ``id``
            values (D-01-8).
        version: Monotonic per ``logical_id`` starting at 1.
        superseded_by: The ``id`` of the version that supersedes this one,
            or ``None`` if this is the current version of its logical chain. Its own
            ``id`` when the chain was retired: nothing replaced it and nothing is current.
        written_at: UTC timestamp of the write. Naive datetimes are rejected.
        written_by: User id, ``"system"``, or a model+tier identifier
            (e.g., ``"frontier:claude-sonnet-4-6"``) for persona_self writes.
        reason: Short free-text rationale. Required for persona_self writes
            (the store enforces this; the model itself does not).
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    source: WriteSource
    logical_id: str
    version: int = Field(default=1, ge=1)
    superseded_by: str | None = None
    written_at: datetime
    written_by: str | None = None
    reason: str | None = None

    @field_validator("written_at", mode="after")
    @classmethod
    def _written_at_must_be_tz_aware(cls, value: datetime) -> datetime:
        return _ensure_utc(value)


def _sorted_metadata_repr(metadata: dict[str, str]) -> str:
    """Deterministic string repr of a metadata dict.

    Used by ``content_hash`` so the hash is stable across insertion orders.
    Key order in the input does not affect the output.
    """
    items = sorted(metadata.items(), key=lambda kv: kv[0])
    return repr(items)


def _compute_content_hash(text: str, metadata: dict[str, str]) -> str:
    """SHA-256 of ``text`` + sorted-metadata repr.

    Same inputs → same output, regardless of metadata key order.
    """
    payload = text.encode("utf-8") + b"\x00" + _sorted_metadata_repr(metadata).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


class PersonaChunk(BaseModel):
    """The atomic unit of typed memory.

    See spec §5.4. Pydantic v2 BaseModel (not a frozen dataclass) so we can
    compute ``content_hash`` via a model validator and enforce tz-aware
    datetimes at the boundary. D-01-12.

    To change a chunk's ``text`` or ``metadata``, build a new one. ``model_copy`` does not run
    the validator below, so a copy keeps the hash of the text it no longer holds, and both
    transports refuse that at write time (:func:`verify_content_hash`). Copying ``id``,
    ``provenance`` and the lifecycle fields is fine: the hash does not cover them.

    Attributes:
        id: Stable identifier. Conventionally produced by :func:`make_chunk_id`,
            though arbitrary strings are accepted to support migrations.
        text: The chunk's textual content.
        metadata: Arbitrary string-keyed metadata. Chroma's storage layer
            only accepts JSON-primitive values, so we restrict to strings.
        distance: Set by ``MemoryStore.query`` on retrieved chunks; never
            populated by writers.
        relevance: Set beside ``distance`` when the search model's distances do not read as
            ``1 - similarity`` on the scale recall was tuned on. Read :attr:`similarity`.
        content_hash: SHA-256 of ``text`` + sorted-metadata repr. Computed
            at construction if not supplied; if supplied, it must match the
            computed value (tamper check).
        provenance: Audit metadata for mutable-store chunks. ``None`` for
            identity-store chunks.
        created_at: UTC creation timestamp. Naive datetimes are rejected.
        strength: Usage-reinforcement counter (Spec K8, K8-D-3/5): recall
            increments it and resets the decay clock. Hash-EXCLUDED lifecycle
            state — mutating it never changes chunk identity or forces a
            re-embed (the ``distance``/``provenance`` class, NOT the
            ``metadata`` class).
        last_recalled_at: When the chunk last surfaced in recall (the decay
            clock's reset point; ``created_at`` is the fallback). Hash-excluded.
        band: The fidelity band of the chunk's DISPLAY (K8-D-3: 0 = FULL/raw
            text; 1 = gist). Materialized by the background tiering pass; a
            stale value between passes is harmless (display fidelity only,
            never correctness — raw text + embedding are permanent).
            Hash-excluded.
        pinned: The chunk-level constraint class (K8-D-3 as amended at T2):
            pinned chunks never demote out of FULL display. First-class and
            hash-excluded — pin-toggling must never trip the tamper check.
        member_ids: On gist rows (``store_kind='episodic_gist'``) the ordered
            ids of the raw member chunks this gist summarises (the drill-down
            pointers, K8-D-2). Empty on raw chunks. Hash-excluded.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    text: str
    metadata: dict[str, str] = Field(default_factory=dict)
    distance: float | None = None
    relevance: float | None = None
    content_hash: str = ""
    provenance: ChunkProvenance | None = None
    created_at: datetime
    # --- Spec K8 lifecycle state (hash-excluded by construction: the content
    # hash covers text + metadata only — see _populate_or_verify_content_hash).
    strength: int = Field(default=1, ge=1)
    last_recalled_at: datetime | None = None
    band: int = Field(default=0, ge=0)
    pinned: bool = False
    member_ids: tuple[str, ...] = ()

    @field_validator("created_at", mode="after")
    @classmethod
    def _created_at_must_be_tz_aware(cls, value: datetime) -> datetime:
        return _ensure_utc(value)

    @model_validator(mode="after")
    def _populate_or_verify_content_hash(self) -> PersonaChunk:
        expected = _compute_content_hash(self.text, self.metadata)
        if not self.content_hash:
            # Frozen models forbid setattr; rebuild via model_copy to inject
            # the computed hash without going through __setattr__.
            object.__setattr__(self, "content_hash", expected)
            return self
        if self.content_hash != expected:
            msg = f"content_hash mismatch: expected {expected!r}, got {self.content_hash!r}"
            raise ValueError(msg)
        return self

    @property
    def similarity(self) -> float | None:
        """How well a retrieved chunk answers its query, about 0 to 1; ``None`` if not queried."""
        if self.relevance is not None:
            return self.relevance
        return None if self.distance is None else 1.0 - self.distance


def verify_content_hash(chunk: PersonaChunk) -> None:
    """Refuse a chunk whose ``content_hash`` does not match its text and metadata (R9-210).

    The constructor checks this, but ``model_copy`` skips the constructor, so a stale chunk can
    exist. The transports call this first in ``upsert``: every writer goes through one of them,
    and refusing here is the difference between a bad row that cannot land and a good-looking
    row that raises on some later read.

    Raises:
        ChunkIntegrityError: The hash does not match. The chunk's id is in the error; its text
            is not, because this reaches logs.
    """
    if chunk.content_hash != _compute_content_hash(chunk.text, chunk.metadata):
        msg = (
            "chunk does not match its content_hash; it was probably edited with model_copy, "
            "which does not recompute the hash, so build a new PersonaChunk instead"
        )
        raise ChunkIntegrityError(msg, context={"chunk_id": chunk.id})

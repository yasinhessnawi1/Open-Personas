"""Persona CRUD + memory-store population (spec 08, T07, D-08-8).

Business logic for the persona endpoints, decoupled from FastAPI. Each function
takes the RLS-scoped resources the route resolves (the connection + the RLS
engine), so every DB access — the ``personas`` row AND the memory-chunk writes
through the typed stores — runs under the authenticated tenant's scope (D-08-1).

On create, the persona's identity/self_facts/worldview entries are embedded and
written to ``memory_chunks`` via the four typed stores composing
``PostgresBackend`` — exactly the CLI's composition, but RLS-scoped and on
Postgres (D-08-8). Episodic starts empty (runtime-written).
"""

from __future__ import annotations

import hashlib
import json
import shutil
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Literal

import yaml
from persona.audit import AuditLogger, JSONLAuditLogger
from persona.errors import ChainConflictError, PersonaError, PersonaNotFoundError
from persona.language_capability import serviceability_warning
from persona.logging import get_logger
from persona.registry import PersonaRegistry
from persona.schema.defaults import ensure_default_capabilities
from persona.schema.persona import HologramPart, Persona, PersonaHologram
from persona.schema.safety import SAFETY_CONSTRAINT, ensure_safety_constraint
from persona.stores import (
    EpisodicStore,
    IdentityStore,
    SelfFactsStore,
    WorldviewStore,
)
from persona.stores.embedder import SentenceTransformerEmbedder
from persona.stores.postgres import PostgresBackend
from pydantic import ValidationError
from sqlalchemy import delete, func, insert, select, update

from persona_api.db.models import connector_channels as connector_channels_t
from persona_api.db.models import conversations as conversations_t
from persona_api.db.models import document_index_backlog as document_index_backlog_t
from persona_api.db.models import files as files_t
from persona_api.db.models import persona_complete
from persona_api.db.models import personas as personas_t
from persona_api.errors import PersonaChangedElsewhereError
from persona_api.schemas import PersonaSummary
from persona_api.services import audit_service, notifications_service
from persona_api.workspace_paths import is_persona_id, new_persona_id, persona_root
from persona_api.yaml_reader import read_yaml

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from persona.stores.backend import Backend
    from persona.stores.embedder import Embedder
    from sqlalchemy import Connection, Engine

__all__ = [
    "NO_HOLOGRAM",
    "canonical_part",
    "create_persona",
    "default_embedder",
    "delete_persona",
    "delete_persona_row",
    "get_persona",
    "hologram_fingerprint",
    "hologram_from_yaml",
    "list_personas",
    "load_persona_from_yaml",
    "lock_persona_row",
    "lock_persona_yaml",
    "notify_persona_ready",
    "persona_display_name",
    "persona_exists",
    "persona_name_from_yaml",
    "remove_persona_folder",
    "set_avatar_url",
    "set_hologram",
    "summary_of",
    "update_persona",
    "write_persona_ready",
]


def persona_name_from_yaml(raw: str) -> str | None:
    """Best-effort extract ``identity.name`` from a persona YAML blob (None on any miss).

    Shared by the server-authored notification copy (Spec P6, D4-c/d) — used for
    both the run-terminal and persona-ready notification ``params``.
    """
    try:
        data = yaml.safe_load(raw)
    except yaml.YAMLError:
        return None
    if isinstance(data, dict):
        identity = data.get("identity")
        if isinstance(identity, dict):
            name = identity.get("name")
            if isinstance(name, str):
                return name
    return None


def write_persona_ready(conn: Connection, persona_id: str) -> None:
    """Write the "persona is ready" notification on an existing owner-scoped conn.

    The non-swallowing core shared by BOTH avatar paths (P6-D-4 convergence): the
    in-process :func:`set_avatar_url` and the durable-queue handler. Reads owner +
    name RLS-scoped, then the idempotent create (``(owner, kind, ref_id)`` → one row
    even if both paths fire). NOT best-effort itself — the CALLER owns the
    transaction and the try/except, so a failure rolls back only this write's own
    transaction and never touches the avatar write (D-P6-12).
    """
    row = conn.execute(
        select(personas_t.c.owner_id, personas_t.c.yaml).where(personas_t.c.id == persona_id)
    ).first()
    if row is None:
        return  # persona gone (concurrent delete) — nothing to announce.
    name = persona_name_from_yaml(row.yaml) if row.yaml else None
    params = {"persona": name} if name else {}
    notifications_service.create_notification(
        conn=conn,
        owner_id=row.owner_id,
        kind="persona_ready",
        ref_id=persona_id,
        level="success",
        message_key="notifications.persona.ready",
        params=params,
    )


def notify_persona_ready(*, rls_engine: Engine, persona_id: str) -> None:
    """Best-effort persona-ready notification via a fresh owner-scoped transaction.

    The engine-based convenience for callers that hold an ``Engine`` (the in-process
    avatar hook, :func:`set_avatar_url`). Isolated: its OWN ``begin()`` transaction,
    so a feed-write failure rolls back only this write and NEVER fails the avatar
    write (D-P6-12). The queue handler, which holds only a ``Connection``, wraps
    :func:`write_persona_ready` directly with the same best-effort guard.
    """
    try:
        with rls_engine.begin() as conn:
            write_persona_ready(conn, persona_id)
    except Exception as exc:  # noqa: BLE001 — advisory; never fail the avatar write
        _LOG.warning(
            "persona-ready notification write failed", persona_id=persona_id, error=str(exc)
        )


_LOG = get_logger("services.persona")


def _warn_if_language_unserviceable(persona: Persona) -> None:
    """Author-time voice-language warning (Spec 32 D-32-4).

    Non-blocking: a persona whose declared language the configured voice
    providers can't serve still saves, but the author is warned (the persona's
    calls will fall back to English) before a call rather than during one. The
    complement to the call-time soft-fallback.
    """
    warning = serviceability_warning(persona.identity.language_default)
    if warning is not None:
        _LOG.warning(
            "persona declares an unserviceable voice language (persona_id={pid}): {msg}",
            pid=persona.persona_id or "",
            msg=warning,
        )


def load_persona_from_yaml(yaml_str: str, *, persona_id: str, owner_id: str) -> Persona:
    """Validate a YAML string into a Persona, assigning id + owner (D-08-8).

    Raises ``PersonaError`` on malformed YAML and ``pydantic.ValidationError``
    (mapped to 422 by the handlers) on a schema-shape mismatch.
    """
    try:
        raw = yaml.safe_load(yaml_str)
    except yaml.YAMLError as exc:
        raise PersonaError("invalid YAML", context={"reason": str(exc)[:200]}) from exc
    if not isinstance(raw, dict):
        raise PersonaError(
            "persona YAML must be a top-level mapping",
            context={"actual_type": type(raw).__name__},
        )
    # The API owns id + owner; the YAML's own values (if any) are overridden so
    # a tenant can't author another owner's persona.
    raw["persona_id"] = persona_id
    raw["owner_id"] = owner_id
    return Persona.model_validate(raw)  # ValidationError → 422


def _guard_safety(persona: Persona, yaml_str: str) -> tuple[Persona, str]:
    """Guarantee the mandatory safety constraint on the persona AND the stored YAML.

    Spec 36, D-36-safety-server: direct-create posts a structured YAML with no
    model in the loop, so the drafter prompt's instruction to include the safety
    constraint cannot be relied on. This is the enforcement floor for *every*
    create/update path. The constraint must end up in the **stored** YAML — the
    runtime re-loads the persona from it, so guarding only the in-memory object
    would leave the persona unsafe on its next load.

    Idempotent + churn-free: when the constraint is already present (every
    prebuilt starter and drafter output), the original ``yaml_str`` is returned
    unchanged. Only a submission that stripped the constraint is re-dumped — and
    only then does the stored representation change — re-injecting it as the
    first constraint of the original mapping (authored shape preserved).
    """
    guarded = ensure_safety_constraint(persona)
    if guarded is persona:
        return persona, yaml_str
    raw = yaml.safe_load(yaml_str)
    identity = raw.setdefault("identity", {})
    existing = identity.get("constraints") or []
    identity["constraints"] = [SAFETY_CONSTRAINT, *existing]
    guarded_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    _LOG.warning(
        "re-asserted the mandatory safety constraint on a persona that omitted it "
        "(persona_id={pid})",
        pid=persona.persona_id or "",
    )
    return guarded, guarded_yaml


def _guard_default_capabilities(persona: Persona, yaml_str: str) -> tuple[Persona, str]:
    """Guarantee the default capability floor on the persona AND the stored YAML.

    A persona created without baseline tools/skills can't read uploaded files,
    run code, search the web, or generate documents — so it answers from
    imagination and hallucinates. The authoring prompt suggests a capability set,
    but direct-create posts a structured YAML with no model in the loop, so that
    suggestion cannot be relied on. This is the enforcement floor for *every*
    create/update path. The defaults must end up in the **stored** YAML — the
    runtime re-loads the persona from it, so guarding only the in-memory object
    would leave the persona under-equipped on its next load.

    Idempotent + churn-free: when every default is already present (the common
    case), the original ``yaml_str`` is returned unchanged. Only a submission
    missing one or more defaults is re-dumped — and only then does the stored
    representation change — appending the missing defaults after the persona's
    existing entries (authored order preserved).
    """
    guarded = ensure_default_capabilities(persona)
    if guarded is persona:
        return persona, yaml_str
    raw = yaml.safe_load(yaml_str)
    raw["tools"] = list(guarded.tools)
    raw["skills"] = list(guarded.skills)
    guarded_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    _LOG.warning(
        "added the default capability floor to a persona that omitted some "
        "(persona_id={pid}, tools={tools}, skills={skills})",
        pid=persona.persona_id or "",
        tools=list(guarded.tools),
        skills=list(guarded.skills),
    )
    return guarded, guarded_yaml


def _stored_voice_by_provider(yaml_str: str) -> dict[str, str]:
    """Best-effort extract ``identity.voice_by_provider`` from a CURRENTLY
    STORED persona YAML (read fresh from the row, before it is overwritten).

    The merge base :func:`_remember_voice_by_provider` needs on the update
    path: the incoming PATCH body (already validated into a ``Persona`` by
    the caller) rarely carries this internal memory field forward — the
    editor's ``VoiceSelector`` -> ``PersonaForm`` -> ``PersonaEditor`` autosave
    PATCHes only the fields its form model knows about — so merging against
    the incoming YAML's OWN (usually absent) map silently drops every
    provider entry the PATCH didn't mention (V14-T5c: the bug this fixes).
    Reading the row still in the database and folding it into the merge base
    is what makes the manual re-pick lossless, matching :func:`set_voice`'s
    proven approach of reading the current stored map before merging in the
    new entry. Fails soft (malformed/missing YAML or field → ``{}``) since
    this is a memory *enhancement*, never a reason to fail the write.
    """
    try:
        raw = yaml.safe_load(yaml_str)
    except yaml.YAMLError:
        return {}
    if not isinstance(raw, dict):
        return {}
    identity = raw.get("identity")
    if not isinstance(identity, dict):
        return {}
    by_provider = identity.get("voice_by_provider")
    if not isinstance(by_provider, dict):
        return {}
    return {k: v for k, v in by_provider.items() if isinstance(k, str) and isinstance(v, str)}


def _remember_voice_by_provider(
    persona: Persona, yaml_str: str, *, stored_by_provider: dict[str, str] | None = None
) -> tuple[Persona, str]:
    """Record ``identity.voice`` into the persona's per-provider voice memory.

    Spec V14-T5b (review finding I1's fix): the manual re-pick surface (the
    persona editor's ``VoiceSelector``) PATCHes the persona's FULL YAML via
    :func:`update_persona` — it never calls :func:`set_voice`, so that choke
    point alone cannot see a manual pick. This guard is the create/update-path
    twin: whenever the incoming/authored YAML declares a voice, it is merged
    into ``identity.voice_by_provider[voice.provider]`` on BOTH the persona
    object and the stored YAML — so every surface that can set a voice
    (builder-authored, auto-pick, auto-remap, or a manual re-pick) keeps the
    memory complete, and a later provider flip can restore whichever voice
    this persona last used under that provider.

    V14-T5c fix: the merge base is the union of ``stored_by_provider`` (the
    map still sitting in the database, passed by :func:`update_persona` — see
    :func:`_stored_voice_by_provider`) AND whatever ``persona.identity`` itself
    declares, mirroring :func:`set_voice`'s merge-never-replace guarantee.
    Merging only against the incoming YAML's own (usually absent, on the
    manual re-pick path) map silently dropped every OTHER provider's
    remembered voice — exactly the bug this fixes. :func:`create_persona` has
    no prior stored row, so it omits ``stored_by_provider`` (defaults to
    ``None``), unaffected.

    Idempotent + churn-free, mirroring :func:`_guard_safety`'s shape: a
    voiceless persona with no stored memory, or one whose merged memory already matches what the
    incoming YAML itself declares, is returned unchanged (same object, same
    YAML string) — only an actual new fact (a new pick, or memory recovered
    from the stored row that the incoming YAML didn't carry) triggers a
    re-dump.

    R9-359: where the stored map and the incoming one disagree, the stored entry wins. The
    editor has no control for this map; it sends back the copy it loaded, which a
    ``set_voice`` since may have made stale. Its one fact here is the voice it saves, which
    still wins for that voice's provider. A voiceless save keeps the stored map too.
    """
    voice = persona.identity.voice
    if voice is None and not stored_by_provider:
        return persona, yaml_str
    declared = persona.identity.voice_by_provider or {}
    updated = {**declared, **(stored_by_provider or {})}
    if voice is not None:
        updated[voice.provider] = voice.voice_id
    if updated == declared:
        return persona, yaml_str
    remembered_identity = persona.identity.model_copy(update={"voice_by_provider": updated})
    remembered = persona.model_copy(update={"identity": remembered_identity})

    raw = yaml.safe_load(yaml_str)
    identity = raw.setdefault("identity", {})
    identity["voice_by_provider"] = updated
    remembered_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    return remembered, remembered_yaml


#: How many times one save indexes the memory while newer saves keep landing.
_INDEX_ROUNDS = 5


def _build_registry(
    engine: Engine,
    embedder: Embedder,
    audit_root: Path,
    memory_backend: Backend | None = None,
    audit_logger: AuditLogger | None = None,
) -> PersonaRegistry:
    """Compose the four typed stores over the edition's memory backend.

    Cloud injects ``PostgresBackend`` (RLS-scoped engine); community injects a
    file-based ``ChromaBackend`` (Spec 33 D-33-X-memory-chroma-community). When no
    backend is injected, defaults to ``PostgresBackend`` (the historical CLI-style
    composition) so existing callers are unaffected. A hardcoded ``PostgresBackend``
    here would fail on the community SQLite path with ``no such table:
    memory_chunks`` — the create/update routes pass the app's edition backend.
    """
    backend = memory_backend or PostgresBackend(engine=engine, embedder=embedder)
    # R5-D-2: the app-selected audit backend (Postgres when multi-worker), else
    # the JSONL default (byte-unchanged for CLI / tests that pass no logger).
    audit = audit_logger or JSONLAuditLogger(audit_root)
    stores = {
        "identity": IdentityStore(backend=backend, audit_logger=audit),
        "self_facts": SelfFactsStore(backend=backend, audit_logger=audit),
        "worldview": WorldviewStore(backend=backend, audit_logger=audit),
        "episodic": EpisodicStore(backend=backend, audit_logger=audit),
    }
    return PersonaRegistry(stores=stores, audit_logger=audit)


def create_persona(
    *,
    rls_engine: Engine,
    embedder: Embedder,
    audit_root: Path,
    owner_id: str,
    yaml_str: str,
    avatar_url: str | None = None,
    memory_backend: Backend | None = None,
    audit_logger: AuditLogger | None = None,
    compensate: Callable[[str], object] | None = None,
) -> str:
    """Create a persona: insert the row + populate memory stores (D-08-8).

    Returns the generated ``persona_id`` (always set).

    ``rls_engine`` is RLS-scoped to ``owner_id`` via the request contextvar (the
    pool checkout listener, D-08-1). The ``personas`` row is committed FIRST (its
    own transaction) so the subsequent memory-chunk writes — which the typed
    stores' ``PostgresBackend`` runs on its own pooled connection — satisfy the
    ``memory_chunks.persona_id`` FK (a separate connection can't see an
    uncommitted row; verified in research). Both transactions carry the tenant
    GUC, so RLS holds throughout.

    R9-293: a failure after the row commits leaves a half-made persona (in the owner's list,
    without its identity memory). ``compensate`` is then called with the new persona's id
    (the route erases it through the persona erasure) before the original error is raised
    again; an undo that fails itself is logged and never hides that error.
    """
    persona_id = new_persona_id()
    persona = load_persona_from_yaml(yaml_str, persona_id=persona_id, owner_id=owner_id)
    persona, yaml_str = _guard_safety(persona, yaml_str)
    persona, yaml_str = _guard_default_capabilities(persona, yaml_str)
    persona, yaml_str = _remember_voice_by_provider(persona, yaml_str)
    _warn_if_language_unserviceable(persona)

    # Synthetic-media provenance (Spec R3, R3-D-3): a user-supplied ``avatar_url`` at
    # create IS an upload, so co-write ``avatar_source='uploaded'`` in the SAME INSERT.
    # When ``avatar_url`` is null the row stays ``avatar_source=NULL`` (unknown) — the
    # avatar auto-generation hook (B1/B2) sets ``'generated'`` afterwards if it runs, or
    # it remains unknown (the honest floor). No NULL window for the upload case.
    avatar_source = "uploaded" if avatar_url is not None else None
    with rls_engine.begin() as conn:
        conn.execute(
            insert(personas_t).values(
                id=persona_id,
                owner_id=owner_id,
                yaml=yaml_str,
                schema_version=persona.schema_version,
                avatar_url=avatar_url,
                avatar_source=avatar_source,
                # R9-293 review HIGH-2: hidden until the identity is indexed below.
                create_complete=False,
            )
        )
    # Persona row committed → its FK target is visible to the store connections.
    try:
        registry = _build_registry(rls_engine, embedder, audit_root, memory_backend, audit_logger)
        registry.load_persona(persona)
        with rls_engine.begin() as conn:
            # Review MEDIUM-2: only an incomplete row turns complete. If the abandoned-create
            # sweep took it first, this matches nothing, and the create fails (and is undone)
            # rather than answering for a persona that is gone. Finishing the create is not an
            # edit, so updated_at keeps the INSERT's stamp (onupdate would move it past
            # created_at by however long the identity index took).
            finished = conn.execute(
                update(personas_t)
                .where(personas_t.c.id == persona_id, personas_t.c.create_complete.is_(False))
                .values(create_complete=True, updated_at=personas_t.c.updated_at)
            )
            if finished.rowcount != 1:
                msg = "the persona's create was swept before it finished"
                raise RuntimeError(msg)
            # Review round 3 (Finding 1): a complete persona is an audited one. The audit row
            # commits with the flag, here in the create's thread, so a cancel that lands on the
            # route's await (a shutdown) cannot leave a complete persona with no audit row.
            audit_service.record_in(
                conn, user_id=owner_id, action="persona.create", target=persona_id
            )
    except Exception:
        _undo_create(compensate, persona_id)
        raise
    return persona_id


def _undo_create(compensate: Callable[[str], object] | None, persona_id: str) -> None:
    """Undo a create that failed after its row committed (R9-293); never raises."""
    # The row stays hidden (create_complete is false), and the erasure sweep erases it
    # after ABANDONED_CREATE_GRACE; the alert says an undo is owed (review HIGH-2).
    if compensate is None:
        _LOG.error(
            "OPERATOR ALERT: persona create failed after its row committed and nothing undid "
            "it persona={pid}; the erasure sweep erases it",
            pid=persona_id,
        )
        return
    try:
        compensate(persona_id)
    except PersonaNotFoundError:
        # Review round 3 (Finding 3): the sweep, or an account erasure, removed the row first,
        # so the undo is already done (or running there). Nothing is owed and nobody is paged.
        _LOG.info(
            "persona create undo found the persona already gone persona={pid}", pid=persona_id
        )
    except Exception as exc:  # noqa: BLE001 - the create's own error is the one to raise
        _LOG.error(
            "OPERATOR ALERT: persona create failed and undoing it failed too persona={pid} "
            "error={err}; the erasure sweep erases it",
            pid=persona_id,
            err=type(exc).__name__,
        )


def update_persona(
    *,
    rls_engine: Engine,
    embedder: Embedder,
    audit_root: Path,
    owner_id: str,
    persona_id: str,
    yaml_str: str,
    avatar_url: str | None = None,
    memory_backend: Backend | None = None,
    audit_logger: AuditLogger | None = None,
    expected_updated_at: datetime | None = None,
) -> dict[str, object]:
    """Replace a persona's YAML (re-validated) and re-index its memory; return the row written.

    ``avatar_url`` is updated only when provided (``None`` leaves it untouched —
    a PATCH semantics for the presentation field). When a new ``avatar_url`` is
    supplied this is the **upload-to-change** path: the bytes came from the user,
    so ``avatar_source`` is co-written ``'uploaded'`` in the SAME ``UPDATE`` (Spec
    R3, R3-D-3) — unforgeable synthetic-media provenance, no NULL window. The Art.
    50 disclosure derives from this stored signal.

    V14-T5c: the row's CURRENTLY STORED YAML is read first, in the SAME
    transaction as the write, so :func:`_remember_voice_by_provider` can merge
    the incoming voice into whatever ``voice_by_provider`` memory already sits
    in the database — not just what the PATCH body happens to declare (the
    manual re-pick path's PATCH usually declares none, which previously
    clobbered the memory instead of merging into it).

    R9-359: that read holds the row's lock (:func:`lock_persona_row`), so a ``set_voice``,
    a tool grant or another save waits for this commit, and this waits for theirs, then
    reads what they wrote. Every field of the document is the editor's and is written as
    sent (last write wins), except the voice memory, where the stored entries win.

    R9-359, the version check: ``expected_updated_at`` is the ``updated_at`` the editor
    loaded. When it is given and is not the stored one, something else wrote the persona
    since (a tool grant, a voice, another save) and the editor's whole document would write
    over it, so nothing is written and :class:`PersonaChangedElsewhereError` is raised. When
    it is absent the save goes through as before (older clients). The write moves
    ``updated_at`` through the column's shared ``persona_stamp_after`` (db/models.py).

    The row returned is the one this write stored, read by the ``UPDATE`` itself inside the
    locked transaction: its YAML and its stamp are this save's. The re-index runs after the
    lock is released, so a tool granted in chat meanwhile is not in it, and the editor's
    next save, sending this stamp, is refused rather than dropping the grant.
    """
    persona = load_persona_from_yaml(yaml_str, persona_id=persona_id, owner_id=owner_id)
    persona, yaml_str = _guard_safety(persona, yaml_str)
    persona, yaml_str = _guard_default_capabilities(persona, yaml_str)
    with rls_engine.begin() as conn:
        row = lock_persona_row(conn, persona_id)
        if row is None:
            raise PersonaNotFoundError("persona not found", context={"id": persona_id})
        stored, stored_at = row
        if expected_updated_at is not None and _as_utc(expected_updated_at) != _as_utc(stored_at):
            raise PersonaChangedElsewhereError(
                "this persona changed somewhere else after it was loaded",
                context={"id": persona_id},
            )
        stored_by_provider = _stored_voice_by_provider(stored)
        persona, yaml_str = _remember_voice_by_provider(
            persona, yaml_str, stored_by_provider=stored_by_provider
        )
        _warn_if_language_unserviceable(persona)
        # updated_at is not set here: the column's onupdate (persona_stamp_after) moves it
        # past every earlier stamp in this same UPDATE, as it does for every other writer.
        values: dict[str, object] = {"yaml": yaml_str, "schema_version": persona.schema_version}
        if avatar_url is not None:
            values["avatar_url"] = avatar_url
            values["avatar_source"] = "uploaded"
        written = (
            conn.execute(
                update(personas_t)
                .where(personas_t.c.id == persona_id, persona_complete)
                .values(**values)
                .returning(*personas_t.c)
            )
            .mappings()
            .first()
        )
        if written is None:
            raise PersonaNotFoundError("persona not found", context={"id": persona_id})
    registry = _build_registry(rls_engine, embedder, audit_root, memory_backend, audit_logger)
    _index_saved_text(rls_engine, registry, persona, persona_id=persona_id, owner_id=owner_id)
    return dict(written)


def _index_saved_text(
    rls_engine: Engine,
    registry: PersonaRegistry,
    persona: Persona,
    *,
    persona_id: str,
    owner_id: str,
) -> None:
    """Index a saved persona, and again while a newer save's text is the stored one (R9-390).

    The index runs after the row's lock is released, so of two saves at once the older text can
    be indexed last, which would retire what the newer one added. So the stored text is read
    again afterwards: whoever finishes last sees the newest text and leaves the memory matching
    it. Two saves with different texts can also keep moving the same chains under each other;
    that ends here too, because the older one takes the newer text. Bounded, because each round
    needs another save running at that moment.
    """
    for attempt in range(1, _INDEX_ROUNDS + 1):
        settled = True
        try:
            registry.load_persona(persona)
        except ChainConflictError:
            if attempt == _INDEX_ROUNDS:
                raise
            settled = False
        with rls_engine.begin() as conn:
            stored = conn.execute(
                select(personas_t.c.yaml).where(personas_t.c.id == persona_id)
            ).scalar_one_or_none()
        if stored is None:
            return  # erased meanwhile
        newest = load_persona_from_yaml(str(stored), persona_id=persona_id, owner_id=owner_id)
        if settled and _authored_memory(newest) == _authored_memory(persona):
            return
        persona = newest
    _LOG.warning("persona saves kept overtaking the memory index persona={pid}", pid=persona_id)


def _authored_memory(persona: Persona) -> tuple[object, ...]:
    """The parts of a persona's text that are kept in its memory stores and follow a save."""
    return (persona.self_facts, persona.worldview, persona.episodic)


def set_avatar_url(
    *, rls_engine: Engine, persona_id: str, avatar_url: str, avatar_source: str = "generated"
) -> bool:
    """Set a persona's ``avatar_url`` + provenance presentation fields (Spec 29 D-29-3).

    A narrow, RLS-scoped write for the build-time avatar auto-generation hook:
    unlike :func:`update_persona` it does NOT re-validate the YAML or re-index
    memory — it touches only the ``avatar_url`` + ``avatar_source`` columns. Silent
    if the row is absent (the create transaction just committed it; a concurrent
    delete is a no-op rather than an error, per the idempotency standard). The
    auto-gen hook runs only when ``avatar_url`` was null at create, so this never
    overwrites a user-supplied avatar (D-29 criterion 6).

    ``avatar_source`` is co-written in the SAME ``UPDATE`` as ``avatar_url`` (Spec
    R3, R3-D-3) so the synthetic-media provenance is unforgeable — there is no
    window where the url is set but provenance is NULL. Defaults to ``'generated'``
    because the only caller is the avatar auto-generation hook (the bytes came from
    the image-gen path); the Art. 50 disclosure derives from this stored signal.

    Returns:
        Whether the persona was still there; the hook charges for the picture only then.
    """
    with rls_engine.begin() as conn:
        updated = conn.execute(
            update(personas_t)
            .where(personas_t.c.id == persona_id)
            .values(avatar_url=avatar_url, avatar_source=avatar_source)
        ).rowcount
    # Spec P6 (D4-d): the persona is now visually complete — announce it (the
    # cross-device "persona is ready" bell). Best-effort; never fails the write.
    notify_persona_ready(rls_engine=rls_engine, persona_id=persona_id)
    return bool(updated)


def _as_utc(stamp: datetime) -> datetime:
    """An ``updated_at`` as an aware UTC instant.

    Postgres hands the column back with its zone; SQLite stores it without one, in UTC (its
    ``CURRENT_TIMESTAMP`` is UTC and :func:`~persona_api.db.models.persona_stamp_after` writes
    UTC), and an editor sends back whichever form it was given.
    """
    return stamp.replace(tzinfo=UTC) if stamp.tzinfo is None else stamp.astimezone(UTC)


def lock_persona_yaml(
    conn: Connection, persona_id: str, *, only_complete: bool = True
) -> str | None:
    """The stored YAML from :func:`lock_persona_row`, for a writer that needs no stamp."""
    row = lock_persona_row(conn, persona_id, only_complete=only_complete)
    return None if row is None else row[0]


def lock_persona_row(
    conn: Connection, persona_id: str, *, only_complete: bool = True
) -> tuple[str, datetime] | None:
    """Read a persona's stored YAML and ``updated_at``, holding the row's lock (R9-272).

    Every read-modify-write of the ``yaml`` column reads through this, in the same transaction
    as its write, so two writers never both write from the same old document: the second
    waits for the first to commit and then reads what it wrote. Without it a grant racing
    another grant lost one, and a grant racing a revoke wrote the revoked tool back.

    The lock is ``SELECT ... FOR NO KEY UPDATE`` on Postgres, where row level security still
    scopes the read to the caller's rows: the lock the write itself takes, since no caller
    changes the id or the owner. It holds off every other writer and a delete, but not the
    insert of a conversation, a task or a run of this persona, which only needs the row to
    stay (R9-364). On SQLite, which renders no row lock and whose driver begins a transaction
    only at the first write, it is ``BEGIN IMMEDIATE`` first (as in
    ``BudgetEnforcer._row_lock``), so this must be the transaction's first statement there.
    The wait is bounded by the engine's ``statement_timeout`` on Postgres and the driver's
    busy timeout on SQLite. Callers hold it across nothing but local YAML work: no model,
    network call or user input runs inside the transaction.

    Returns ``None`` when there is no such row (or, with ``only_complete``, its create has
    not finished), and then holds no row lock.
    """
    if conn.dialect.name == "sqlite":
        conn.exec_driver_sql("BEGIN IMMEDIATE")
    query = select(personas_t.c.yaml, personas_t.c.updated_at).where(personas_t.c.id == persona_id)
    if only_complete:
        query = query.where(persona_complete)
    row = conn.execute(query.with_for_update(key_share=True)).first()
    return None if row is None else (str(row[0]), row[1])


def set_voice(*, rls_engine: Engine, persona_id: str, provider: str, voice_id: str) -> None:
    """Inject ``identity.voice`` into a persona's stored YAML (Issue 1, narrow write).

    Reads the current YAML, sets ``identity.voice`` to the ``"provider:voice_id"``
    shorthand the schema accepts (normalised to a ``CatalogueVoice`` at load), and
    rewrites ONLY the ``yaml`` column — no memory re-index, since the voice is read
    from the persona definition at synthesis time, never retrieved semantically.
    Silent if the row is absent or the YAML has no ``identity`` mapping. Mirrors
    :func:`set_avatar_url`'s narrow-write shape; the build-time voice
    auto-assignment hook and the provider-flip auto-remap (below) are the
    programmatic callers, and both run without overwriting the OTHER provider's
    remembered voice.

    Spec V14-T5b (review finding I1's fix): this is the single choke point every
    PROGRAMMATIC voice write flows through (auto-pick at create, auto-remap on a
    provider flip), so it ALSO records the choice into
    ``identity.voice_by_provider[provider]`` — merged, never replaced wholesale,
    so a persona's memory of its OTHER providers' voices survives. A later flip
    back to ``provider`` can then restore this exact ``voice_id`` (lossless
    rollback) instead of losing it or falling to a shared default. The manual
    re-pick path (the persona editor) does not call this function — it PATCHes
    the full YAML via :func:`update_persona`, which records the same memory via
    :func:`_remember_voice_by_provider` so the memory stays complete regardless
    of which surface set the voice.

    R9-272: the read holds the row's lock (:func:`lock_persona_row`), so a tool grant that
    commits while this runs is kept rather than overwritten from the older document.
    R9-359: the write moves ``updated_at`` (the column's ``persona_stamp_after``), so an
    editor that loaded before it is refused rather than writing the old voice back.
    """
    with rls_engine.begin() as conn:
        stored = lock_persona_yaml(conn, persona_id, only_complete=False)
        if stored is None:
            return
        raw = yaml.safe_load(stored)
        if not isinstance(raw, dict) or not isinstance(raw.get("identity"), dict):
            return
        raw["identity"]["voice"] = f"{provider}:{voice_id}"
        by_provider = raw["identity"].get("voice_by_provider")
        if not isinstance(by_provider, dict):
            by_provider = {}
        by_provider[provider] = voice_id
        raw["identity"]["voice_by_provider"] = by_provider
        new_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
        conn.execute(update(personas_t).where(personas_t.c.id == persona_id).values(yaml=new_yaml))


#: The fingerprint of a persona that names no hologram.
NO_HOLOGRAM = "none"


def _identity_of(document: object) -> dict[str, object]:
    identity = document.get("identity") if isinstance(document, dict) else None
    return identity if isinstance(identity, dict) else {}


def _hologram_of(identity: dict[str, object]) -> PersonaHologram | None:
    """``identity.hologram`` read through the schema, or ``None`` when absent or unreadable."""
    try:
        return PersonaHologram.model_validate(identity.get("hologram"))
    except ValidationError:
        return None


def hologram_from_yaml(yaml_str: str) -> PersonaHologram | None:
    """The hologram a stored persona names, or ``None`` when absent or unreadable."""
    try:
        return _hologram_of(_identity_of(read_yaml(yaml_str)))
    except yaml.YAMLError:
        return None


def canonical_part(part: HologramPart) -> dict[str, object]:
    """The one way a part is written down, whatever way it was spelled.

    ``at`` always, ``thick`` on every tube, and every other field only when it says something:
    no turn of zeros, no normal glow, no single repeat, and no size where the shape has none.
    The web writes the same (``storedDesign`` in ``lib/hologram/design.ts``): change both or
    neither. ``+ 0.0`` turns a minus zero into a zero.
    """
    written: dict[str, object] = {"shape": part.shape, "at": [n + 0.0 for n in part.at]}
    if part.profile is not None:
        written["profile"] = [[n + 0.0 for n in point] for point in part.profile]
    elif part.path is not None:
        written["path"] = [[n + 0.0 for n in point] for point in part.path]
        written["thick"] = 0.02 if part.thick is None else part.thick
    elif part.size is not None:
        written["size"] = list(part.size)
    if part.turn is not None and any(part.turn):
        written["turn"] = [n + 0.0 for n in part.turn]
    if part.glow != 1:
        written["glow"] = part.glow
    if part.mirror:
        written["mirror"] = True
    if part.around > 1:
        written["around"] = part.around
    if part.move is not None:
        written["move"] = part.move
    return written


def hologram_fingerprint(yaml_str: str) -> str:
    """Which hologram the document names, as a short value that can be compared later.

    Taken from the canonical form, so the same design written another way (``1`` for ``1.0``,
    a default spelled out) has the same fingerprint and an unrelated save is not mistaken for
    a new choice.
    """
    try:
        return _fingerprint(_identity_of(read_yaml(yaml_str)))
    except yaml.YAMLError:
        return NO_HOLOGRAM


def _fingerprint(identity: dict[str, object]) -> str:
    raw = identity.get("hologram")
    if raw is None:
        return NO_HOLOGRAM
    hologram = _hologram_of(identity)
    if hologram is None:
        canonical = repr(raw)  # json cannot write every value YAML can hold
    elif hologram.look is not None:
        look = hologram.look
        numbers = [float(n) + 0.0 for n in (*look.face, look.shoulders)]  # -0.0 is 0.0
        canonical = json.dumps([hologram.figure, look.hair, look.top, numbers])
    elif hologram.design is None:
        canonical = hologram.figure
    else:
        parts = [canonical_part(part) for part in hologram.design.parts]
        canonical = json.dumps([hologram.figure, hologram.design.name.strip(), parts])
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


def set_hologram(
    conn: Connection, *, persona_id: str, hologram: PersonaHologram, replaces: str
) -> bool:
    """Write ``identity.hologram`` into the stored YAML, if it still is the one to replace.

    A narrow write like :func:`set_voice`: nothing else in the document changes and no memory
    is indexed again. The read holds the row's lock (:func:`lock_persona_row`), so a save that
    commits meanwhile is kept, and this must be the transaction's first statement on SQLite.
    ``replaces`` is the :func:`hologram_fingerprint` the caller started from; when the stored
    one differs, someone chose another hologram since and it stays. Returns whether it wrote.
    """
    stored = lock_persona_yaml(conn, persona_id)
    if stored is None:
        return False
    raw = yaml.safe_load(stored)
    if not isinstance(raw, dict) or not isinstance(raw.get("identity"), dict):
        return False
    if _fingerprint(raw["identity"]) != replaces:
        return False
    raw["identity"]["hologram"] = hologram.model_dump(mode="json")
    new_yaml = yaml.safe_dump(raw, sort_keys=False, allow_unicode=True)
    conn.execute(update(personas_t).where(personas_t.c.id == persona_id).values(yaml=new_yaml))
    return True


def get_persona(*, rls_engine: Engine, persona_id: str) -> dict[str, object]:
    """Return a persona row (RLS-scoped → 404 if not the caller's)."""
    with rls_engine.begin() as conn:
        row = (
            conn.execute(select(personas_t).where(personas_t.c.id == persona_id, persona_complete))
            .mappings()
            .first()
        )
    if row is None:
        raise PersonaNotFoundError("persona not found", context={"id": persona_id})
    return dict(row)


def persona_display_name(*, rls_engine: Engine, persona_id: str) -> str | None:
    """Resolve a persona's display name from its id (RLS-scoped), or ``None`` if unknown.

    The K5 Memory panel's "learned by <persona>" attribution (R-K5-PROV-PERSONA): reads
    the caller's persona row and extracts ``identity.name`` from its YAML. Owner-scoped by
    the RLS engine, so another tenant's id resolves to ``None`` (never leaks a name). Kept
    fail-soft — a parse miss or absent persona degrades to the source-based fallback, never
    an error on a read path.
    """
    with rls_engine.begin() as conn:
        row = (
            conn.execute(
                select(personas_t.c.yaml).where(personas_t.c.id == persona_id, persona_complete)
            )
            .mappings()
            .first()
        )
    if row is None:
        return None
    return persona_name_from_yaml(row["yaml"])


def list_personas(*, rls_engine: Engine, limit: int, offset: int) -> list[dict[str, object]]:
    """List the caller's personas (RLS-scoped), paginated."""
    with rls_engine.begin() as conn:
        rows = (
            conn.execute(
                select(personas_t)
                .where(persona_complete)
                .order_by(personas_t.c.created_at.desc())
                .limit(limit)
                .offset(offset)
            )
            .mappings()
            .all()
        )
    return [dict(r) for r in rows]


def conversation_counts(*, rls_engine: Engine) -> dict[str, int]:
    """Conversations per persona for the caller (one RLS-scoped GROUP BY).

    Spec 35: feeds ``PersonaSummary.conversation_count`` for the whole library
    page in a single query — never per-persona. RLS scopes it to the owner.
    """
    with rls_engine.begin() as conn:
        rows = conn.execute(
            select(conversations_t.c.persona_id, func.count().label("n")).group_by(
                conversations_t.c.persona_id
            )
        ).all()
    return {str(persona_id): int(n) for persona_id, n in rows}


def conversation_count_for(*, rls_engine: Engine, persona_id: str) -> int:
    """Conversation count for one persona (RLS-scoped) — the episodic source."""
    with rls_engine.begin() as conn:
        n = conn.execute(
            select(func.count())
            .select_from(conversations_t)
            .where(conversations_t.c.persona_id == persona_id)
        ).scalar_one()
    return int(n)


def delete_persona(
    *, rls_engine: Engine, persona_id: str, workspace_root: Path | None = None, owner_id: str
) -> None:
    """Delete a persona's row (which cascades conversations), and its folder if asked.

    Memory rows are not reached by this (``memory_chunks`` has had no foreign key since
    migration 007). The route no longer calls it alone: a persona delete is an erasure
    (R9-284, :mod:`persona_api.services.erasure_start`), which calls this for the row and
    leaves the folder, memory and the rest to the erase job. ``workspace_root`` stays for
    callers that delete a row and its folder together.

    Order, and why (R9-284 audit and its review, 2026-11-07). Everything runs in ONE
    transaction, and the files go last inside it:

    1. The id must be a minted persona id. An id of ``..`` used to remove the whole workspace
       and only then learn there was no such persona; now it never reaches the database.
    2. The persona must be the caller's: the lookup names the owner explicitly, so the
       community engine (no row level security) cannot reach another owner's persona.
    3. Channels that have this persona foregrounded forget it. The channel's foreign key is
       composite, ``(active_persona_id, owner_id)``, and its plain ``ON DELETE SET NULL``
       nulls the NOT NULL ``owner_id`` too, so the row delete below used to fail there
       (migration 060 narrows the action on Postgres 15 and later; SQLite cannot, so this
       stays).
    4. The row delete, scoped to the owner. Every constraint here is checked immediately, so
       a database refusal surfaces now, before a single file is touched.
    5. The folder, resolved through :func:`persona_api.workspace_paths.persona_root`, which
       refuses anything but exactly one persona folder below the owner's. If it cannot be
       removed the error propagates and the transaction rolls back, so the row is still
       there and the user can delete again. Errors used to be ignored.

    The trade, against Spec 13 D-13-4's files-before-row: the files now go after the
    database has accepted the delete and before it commits. The one case that loses files
    and keeps the row is a commit that fails after every statement succeeded (a dropped
    connection at that instant), where the old order lost files on any database refusal,
    and the composite foreign key refused every time. Removing a partly removed folder again
    is harmless, so a retry finishes the job. The erase work (R9-284) replaces this with a
    ledger and a resumable job.
    """
    not_found = PersonaNotFoundError("persona not found", context={"id": persona_id[:80]})
    if not is_persona_id(persona_id):
        raise not_found
    with rls_engine.begin() as conn:
        owned = conn.execute(
            select(personas_t.c.id)
            .where(personas_t.c.id == persona_id, personas_t.c.owner_id == owner_id)
            .with_for_update()
        ).first()
        if owned is None:
            raise not_found
        if delete_persona_row(conn, owner_id=owner_id, persona_id=persona_id) == 0:
            raise not_found
        if workspace_root is not None:
            remove_persona_folder(workspace_root, owner_id=owner_id, persona_id=persona_id)


def persona_exists(engine: Engine, persona_id: str) -> bool:
    """Whether the persona's row is still there, as the engine's role sees it (R9-284)."""
    with engine.connect() as conn:
        found = conn.execute(select(personas_t.c.id).where(personas_t.c.id == persona_id))
        return found.first() is not None


def delete_index_backlog(conn: Connection, *, owner_id: str, persona_id: str) -> int:
    """Drop the persona's documents waiting for the index; a waiting name can hold a file's."""
    return conn.execute(
        delete(document_index_backlog_t).where(
            document_index_backlog_t.c.persona_id == persona_id,
            document_index_backlog_t.c.owner_id == owner_id,
        )
    ).rowcount


def delete_persona_row(
    conn: Connection, *, owner_id: str, persona_id: str, only_incomplete: bool = False
) -> int:
    """Delete the persona's row, scoped to its owner, and return how many rows went (0 or 1).

    Channels that have this persona foregrounded forget it first. The channel's foreign key is
    composite, ``(active_persona_id, owner_id)``, and its plain ``ON DELETE SET NULL`` nulls
    the NOT NULL ``owner_id`` too (migration 060 narrows that on Postgres 15 and later; SQLite
    cannot). The persona's files go before the row too (Spec FV0): the cascade can reach a
    conversation before its document's file, whose ``ON DELETE SET NULL`` then breaks
    ``files_document_ref_check`` and refuses the whole delete. Their bytes are the caller's.
    So do its documents waiting for the index, which no foreign key ties to the persona.
    The foreign key cascade then takes conversations, messages, tasks, runs and the rest.
    Runs inside the caller's transaction; 0 when the row is already gone, which is what a
    resumed erasure finds.

    ``only_incomplete`` deletes the row only while its create has not finished (R9-293 round 3,
    Finding 4): on SQLite, which has no row lock, a create can finish between the abandoned
    sweep's check and this delete, and its row must then stay. The caller rolls back on 0, so
    the channel update above does not outlive a row that stays.
    """
    conn.execute(
        update(connector_channels_t)
        .where(
            connector_channels_t.c.active_persona_id == persona_id,
            connector_channels_t.c.owner_id == owner_id,
        )
        .values(active_persona_id=None)
    )
    conn.execute(
        delete(files_t).where(files_t.c.persona_id == persona_id, files_t.c.owner_id == owner_id)
    )
    delete_index_backlog(conn, owner_id=owner_id, persona_id=persona_id)
    which = [personas_t.c.id == persona_id, personas_t.c.owner_id == owner_id]
    if only_incomplete:
        which.append(personas_t.c.create_complete.is_(False))
    result = conn.execute(delete(personas_t).where(*which).returning(personas_t.c.id))
    return 0 if result.first() is None else 1


def remove_persona_folder(workspace_root: Path, *, owner_id: str, persona_id: str) -> bool:
    """Remove the persona's local folder and say whether there was one.

    Resolved through :func:`persona_api.workspace_paths.persona_root`, which refuses anything
    but exactly one persona folder below the owner's. Errors propagate: a folder that could
    not be removed is not reported gone. Removing a partly removed folder again is harmless.
    """
    folder = persona_root(workspace_root, owner_id, persona_id)
    if not folder.exists():
        return False
    shutil.rmtree(folder)
    return True


def default_embedder(model_name: str) -> SentenceTransformerEmbedder:
    """The production embedder (bge-small-en-v1.5, 384-dim).

    Pinned to CPU (matching persona-voice's agent embedder): ``device="auto"``
    selects Apple MPS on a Mac, where a lazy/threaded device-move can raise
    "Cannot copy out of meta tensor" and the load is slower; bge-small encodes in
    <10ms on CPU, so CPU is both robust and fast enough for the create-time
    memory-population pass.
    """
    return SentenceTransformerEmbedder(model_name=model_name, device="cpu")


def summary_of(row: dict[str, object], *, conversation_count: int = 0) -> PersonaSummary:
    """Build a list-view summary from a persona row.

    name/role + the Spec-35 capability glance (language + tools/skills/
    constraints counts) all come from the SAME stored YAML this row already
    carries — no extra query. ``conversation_count`` is supplied by the caller
    (one GROUP-BY for the whole page, never per persona).
    """
    name, role = "", ""
    language = "en"
    form: Literal["human", "synthetic"] | None = None
    hologram: PersonaHologram | None = None
    tools_count = skills_count = constraints_count = 0
    try:
        parsed = read_yaml(str(row["yaml"]))
        if isinstance(parsed, dict):
            identity = parsed.get("identity", {})
            identity = identity if isinstance(identity, dict) else {}
            name = str(identity.get("name", ""))
            role = str(identity.get("role", ""))
            language = _language_of(identity.get("language_default"))
            form = _form_of(identity.get("presentation"))
            hologram = _hologram_of(identity)
            constraints_count = _len_of(identity.get("constraints"))
            tools_count = _len_of(parsed.get("tools"))
            skills_count = _len_of(parsed.get("skills"))
    except (yaml.YAMLError, AttributeError):
        pass  # a malformed stored YAML still lists, just without the extras
    avatar = row.get("avatar_url")
    return PersonaSummary(
        id=str(row["id"]),
        name=name,
        role=role,
        avatar_url=str(avatar) if avatar is not None else None,
        created_at=row["created_at"],  # type: ignore[arg-type]
        updated_at=row["updated_at"],  # type: ignore[arg-type]
        language=language,
        tools_count=tools_count,
        skills_count=skills_count,
        constraints_count=constraints_count,
        conversation_count=conversation_count,
        form=form,
        hologram=hologram,
    )


def _form_of(value: object) -> Literal["human", "synthetic"] | None:
    """``identity.presentation.form`` from a raw YAML mapping, or ``None`` (R9-155).

    ``None`` means the persona did not say, which is what every persona
    authored before the field existed says, and the list view renders that
    exactly as it renders a persona today. Anything unrecognised is also
    ``None``: a list card is not the place to fail on a malformed document.
    """
    if not isinstance(value, dict):
        return None
    form = value.get("form")
    normalised = form.strip().lower() if isinstance(form, str) else ""
    if normalised == "human":
        return "human"
    if normalised == "synthetic":
        return "synthetic"
    return None


def _len_of(value: object) -> int:
    """Length of a YAML list field, or 0 when absent/malformed."""
    return len(value) if isinstance(value, list) else 0


def _language_of(value: object) -> str:
    """ISO-639-1 language code from the YAML ``language_default``.

    YAML's bool keywords bite here: an unquoted ``no`` (Norwegian's own ISO
    code!) parses to ``False`` and ``yes`` to ``True``. Map those back so a
    Norwegian persona reads as ``no``, not ``False``. Empty/None → ``en``.
    """
    if value is False:
        return "no"
    if value is True:
        return "yes"
    return str(value) if value else "en"

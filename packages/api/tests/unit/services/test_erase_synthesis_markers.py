"""No synthesis marker outlives its conversation or its persona (R9-303).

``synthesis_markers`` has no persona column and no foreign key to the conversation, so no
cascade ever reaches it. Three deletes name it instead:

- deleting one conversation deletes its marker, in the same transaction;
- the persona erasure's row step deletes the markers of the persona's conversations, joined
  through them, in the transaction that deletes the row and before the cascade takes them;
- its ``late_writes`` step deletes again by the conversation ids the ledger captured, for a
  marker a synthesis already past its check wrote after the row step, and for a resume.

The table is cloud only, so here it is added by hand to a community database; the Postgres
editions are pinned in tests/integration/test_erase_persona_postgres.py.
"""

from __future__ import annotations

from collections.abc import Iterator  # noqa: TC003 - a fixture annotation
from typing import TYPE_CHECKING

import pytest
from _erase_seed import (
    OTHER_OWNER,
    OWNER,
    PERSONA,
    SIBLING,
    STRANGER,
    Seeded,
    SeedTemplates,
    conversation_of,
    delete_marked_conversations,
    legacy_edition,
    persona_markers,
    row,
)
from persona_api.db.models import synthesis_markers, users
from persona_api.errors import ConversationNotFoundError
from persona_api.services import chat_service, erasure_service
from persona_api.services.erasure_ledger import ErasureLedger, ErasureState, SubjectKind
from persona_api.services.erasure_service import (
    PersonaEraseDeps,
    capture_persona,
    delete_row_capturing,
    erase_persona,
)
from sqlalchemy import MetaData, inspect, select

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from persona_api.services.erasure_ledger import Erasure
    from sqlalchemy.engine import Engine

_PERSONAS = ((OWNER, PERSONA), (OWNER, SIBLING), (OTHER_OWNER, STRANGER))
_LIVE = sorted(
    [
        (OWNER, conversation_of(PERSONA)),
        (OWNER, conversation_of(SIBLING)),
        (OTHER_OWNER, conversation_of(STRANGER)),
    ]
)


def _add_marker_table(engine: Engine) -> None:
    """The cloud table on SQLite: its uuid default is Postgres only, and every row names its id."""
    target = MetaData()
    users.to_metadata(target)
    table = synthesis_markers.to_metadata(target)
    table.c.id.server_default = None
    target.create_all(engine, tables=[table])


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        row(conn, "users", id=OWNER, email="alice@x.test")
        row(conn, "users", id=OTHER_OWNER, email="bob@x.test")
        for owner, pid in _PERSONAS:
            row(conn, "personas", id=pid, owner_id=owner, yaml="x: 1")
            row(
                conn,
                "conversations",
                id=conversation_of(pid),
                owner_id=owner,
                persona_id=pid,
                title="t",
                origin="chat",
            )
            persona_markers(conn, owner, pid)
    delete_marked_conversations(engine)


@pytest.fixture
def engine(tmp_path: Path, erase_templates: SeedTemplates) -> Iterator[Engine]:
    engine = erase_templates.community_engine(tmp_path)
    _add_marker_table(engine)
    _seed(engine)
    yield engine
    engine.dispose()


def _claim(engine: Engine) -> Erasure:
    with engine.connect() as conn:
        captured = capture_persona(conn, owner_id=OWNER, persona_id=PERSONA)
    return ErasureLedger(engine).claim(
        owner_id=OWNER, subject_kind=SubjectKind.PERSONA, subject_id=PERSONA, captured=captured
    )


def _markers(engine: Engine) -> list[tuple[str, str]]:
    t = synthesis_markers
    with engine.connect() as conn:
        rows = conn.execute(select(t.c.owner_id, t.c.interaction_id)).all()
    return sorted((str(owner), str(interaction)) for owner, interaction in rows)


def _marker(
    engine: Engine, marker_id: str, owner: str, conversation: str, kind: str = "conversation"
) -> None:
    with engine.begin() as conn:
        row(
            conn,
            "synthesis_markers",
            id=marker_id,
            owner_id=owner,
            interaction_kind=kind,
            interaction_id=conversation,
        )


# Deleting one conversation.


def test_a_deleted_conversation_takes_its_marker_with_it(engine: Engine) -> None:
    """The seed deleted each persona's second conversation: only the live markers are left."""
    assert _markers(engine) == _LIVE

    chat_service.delete_conversation(rls_engine=engine, conversation_id=conversation_of(SIBLING))

    assert (OWNER, conversation_of(SIBLING)) not in _markers(engine)
    assert len(_markers(engine)) == len(_LIVE) - 1


def test_a_conversation_delete_leaves_another_owners_marker_naming_the_same_id(
    engine: Engine,
) -> None:
    """Owner scoped by the deleted row's own owner: an id is never proof of whose marker it is."""
    _marker(engine, "marker_foreign", OTHER_OWNER, conversation_of(SIBLING))

    chat_service.delete_conversation(rls_engine=engine, conversation_id=conversation_of(SIBLING))

    assert (OTHER_OWNER, conversation_of(SIBLING)) in _markers(engine)
    assert (OWNER, conversation_of(SIBLING)) not in _markers(engine)


def test_a_marker_of_another_kind_naming_the_same_id_stays(engine: Engine) -> None:
    """Only a conversation marker is the conversation's: a run that carries the same id
    keeps its own."""
    _marker(engine, "marker_run", OWNER, conversation_of(SIBLING), kind="agentic_run")

    chat_service.delete_conversation(rls_engine=engine, conversation_id=conversation_of(SIBLING))

    t = synthesis_markers
    with engine.connect() as conn:
        left = conn.execute(
            select(t.c.interaction_kind).where(
                t.c.owner_id == OWNER, t.c.interaction_id == conversation_of(SIBLING)
            )
        ).all()
    assert [str(kind) for (kind,) in left] == ["agentic_run"]


def test_a_conversation_that_is_not_there_deletes_no_marker(engine: Engine) -> None:
    """No row, no owner: the 404 is raised and nothing else changes."""
    _marker(engine, "marker_stray", OWNER, "convnotthere")

    with pytest.raises(ConversationNotFoundError):
        chat_service.delete_conversation(rls_engine=engine, conversation_id="convnotthere")

    assert (OWNER, "convnotthere") in _markers(engine)


# The persona erasure's row step.


def test_the_row_step_takes_the_markers_of_the_personas_conversations(engine: Engine) -> None:
    assert (OWNER, conversation_of(PERSONA)) in _markers(engine)

    assert delete_row_capturing(engine, _claim(engine)) == 1

    assert _markers(engine) == sorted(
        [(OWNER, conversation_of(SIBLING)), (OTHER_OWNER, conversation_of(STRANGER))]
    )


def test_a_conversation_started_after_the_claim_loses_its_marker_too(engine: Engine) -> None:
    """The markers are read under the row lock, with the conversations the row step finds."""
    erasure = _claim(engine)
    late = "convlateaaaaaa"
    with engine.begin() as conn:
        row(conn, "conversations", id=late, owner_id=OWNER, persona_id=PERSONA, origin="chat")
    _marker(engine, "marker_late", OWNER, late)

    assert delete_row_capturing(engine, erasure) == 1

    assert (OWNER, late) not in _markers(engine)


def test_another_owners_marker_naming_the_same_id_stays(engine: Engine) -> None:
    """The delete is owner scoped: an id is never taken as proof of whose marker it is."""
    _marker(engine, "marker_foreign", OTHER_OWNER, conversation_of(PERSONA))

    assert delete_row_capturing(engine, _claim(engine)) == 1

    assert (OTHER_OWNER, conversation_of(PERSONA)) in _markers(engine)


def test_the_legacy_edition_has_no_markers_and_both_deletes_still_work(
    tmp_path: Path, erase_templates: SeedTemplates
) -> None:
    engine = erase_templates.community_engine(tmp_path)
    try:
        assert not inspect(engine).has_table("synthesis_markers")
        _seed(engine)

        chat_service.delete_conversation(
            rls_engine=engine, conversation_id=conversation_of(SIBLING)
        )
        assert delete_row_capturing(engine, _claim(engine)) == 1
    finally:
        engine.dispose()


# The persona erasure's late_writes step.


@pytest.fixture
def marked(tmp_path: Path, embedder: object, erase_templates: SeedTemplates) -> Iterator[Seeded]:
    """The whole legacy seed, with the cloud marker table and a marker on every conversation."""
    with legacy_edition(tmp_path, embedder, erase_templates) as seeded:  # type: ignore[arg-type]
        _add_marker_table(seeded.engine)
        for owner, pid in _PERSONAS:
            _marker(seeded.engine, f"marker_{pid[-6:]}", owner, conversation_of(pid))
        yield seeded


def _deps(seeded: Seeded) -> PersonaEraseDeps:
    return PersonaEraseDeps(
        engine=seeded.engine,
        memory_backend=seeded.memory,
        audit_logger=seeded.audit,
        file_storage=seeded.storage,
        workspace_root=seeded.workspace_root,
        audit_root=seeded.audit_root,
    )


def _with_a_late_marker_after(
    step: str, seeded: Seeded
) -> tuple[tuple[str, Callable[..., dict[str, int]]], ...]:
    """The steps, with a synthesis past its check before the row step writing after ``step``."""

    def late(original: Callable[..., dict[str, int]]) -> Callable[..., dict[str, int]]:
        def wrapped(deps: PersonaEraseDeps, erasure: Erasure) -> dict[str, int]:
            counts = original(deps, erasure)
            _marker(seeded.engine, "marker_late", OWNER, conversation_of(PERSONA))
            return counts

        return wrapped

    steps = dict(erasure_service.STEPS)
    steps[step] = late(steps[step])
    return tuple(steps.items())


def _done(seeded: Seeded) -> Erasure:
    done = ErasureLedger(seeded.engine).get(SubjectKind.PERSONA, PERSONA)
    assert done is not None
    return done


def test_an_erasure_with_nothing_late_counts_no_late_marker(marked: Seeded) -> None:
    erase_persona(_deps(marked), _claim(marked.engine))

    assert _done(marked).counts["late_writes"]["synthesis_markers"] == 0
    assert _markers(marked.engine) == sorted(
        [(OWNER, conversation_of(SIBLING)), (OTHER_OWNER, conversation_of(STRANGER))]
    )


def test_a_marker_written_after_the_row_step_is_swept_by_the_late_writes(
    marked: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Review MEDIUM-2: no conversation is left to join through, so the captured ids find it."""
    monkeypatch.setattr(erasure_service, "STEPS", _with_a_late_marker_after("rows", marked))

    erase_persona(_deps(marked), _claim(marked.engine))

    assert (OWNER, conversation_of(PERSONA)) not in _markers(marked.engine)
    assert _done(marked).counts["late_writes"]["synthesis_markers"] == 1
    assert (OWNER, conversation_of(SIBLING)) in _markers(marked.engine)
    assert (OTHER_OWNER, conversation_of(STRANGER)) in _markers(marked.engine)


def test_a_resumed_erasure_sweeps_a_marker_written_while_it_was_failed(
    marked: Seeded, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row went in the first run; the resume finds the late marker by the captured ids."""
    original = tuple(erasure_service.STEPS)

    def broken(_deps: PersonaEraseDeps, _erasure: Erasure) -> dict[str, int]:
        raise OSError("the files step failed")

    monkeypatch.setattr(
        erasure_service,
        "STEPS",
        tuple((name, broken if name == "files" else step) for name, step in original),
    )
    with pytest.raises(OSError, match="files step"):
        erase_persona(_deps(marked), _claim(marked.engine))
    failed = _done(marked)
    assert failed.state is ErasureState.FAILED
    _marker(marked.engine, "marker_late", OWNER, conversation_of(PERSONA))

    monkeypatch.setattr(erasure_service, "STEPS", original)
    erase_persona(_deps(marked), failed)

    assert _done(marked).state is ErasureState.COMPLETE
    assert (OWNER, conversation_of(PERSONA)) not in _markers(marked.engine)
    assert (OWNER, conversation_of(SIBLING)) in _markers(marked.engine)


def test_the_late_sweep_is_owner_scoped(marked: Seeded, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another owner's marker naming a captured id stays: the sweep reads no conversation."""
    _marker(marked.engine, "marker_foreign", OTHER_OWNER, conversation_of(PERSONA))
    monkeypatch.setattr(erasure_service, "STEPS", _with_a_late_marker_after("rows", marked))

    erase_persona(_deps(marked), _claim(marked.engine))

    assert (OTHER_OWNER, conversation_of(PERSONA)) in _markers(marked.engine)
    assert (OWNER, conversation_of(PERSONA)) not in _markers(marked.engine)

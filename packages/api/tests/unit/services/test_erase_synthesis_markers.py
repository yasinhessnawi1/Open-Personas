"""A persona erasure takes the synthesis markers of its conversations (R9-303).

``synthesis_markers`` has no persona column and no foreign key to the conversation, so the
persona's cascade never reaches it. The row step deletes the markers of the persona's
conversations, joined through them, in the transaction that deletes the row and before the
cascade takes the conversations. The table is cloud only, so here it is added by hand to a
community database; the Postgres editions are pinned in
tests/integration/test_erase_persona_postgres.py.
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
    SeedTemplates,
    conversation_of,
    persona_markers,
    row,
)
from persona_api.db.models import synthesis_markers, users
from persona_api.services.erasure_ledger import ErasureLedger, SubjectKind
from persona_api.services.erasure_service import capture_persona, delete_row_capturing
from sqlalchemy import MetaData, inspect, select

if TYPE_CHECKING:
    from pathlib import Path

    from persona_api.services.erasure_ledger import Erasure
    from sqlalchemy.engine import Engine

_PERSONAS = ((OWNER, PERSONA), (OWNER, SIBLING), (OTHER_OWNER, STRANGER))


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
        row(
            conn,
            "synthesis_markers",
            id="marker_late",
            owner_id=OWNER,
            interaction_kind="conversation",
            interaction_id=late,
        )

    assert delete_row_capturing(engine, erasure) == 1

    assert (OWNER, late) not in _markers(engine)


def test_another_owners_marker_naming_the_same_id_stays(engine: Engine) -> None:
    """The delete is owner scoped: an id is never taken as proof of whose marker it is."""
    with engine.begin() as conn:
        row(
            conn,
            "synthesis_markers",
            id="marker_foreign",
            owner_id=OTHER_OWNER,
            interaction_kind="conversation",
            interaction_id=conversation_of(PERSONA),
        )

    assert delete_row_capturing(engine, _claim(engine)) == 1

    assert (OTHER_OWNER, conversation_of(PERSONA)) in _markers(engine)


def test_the_legacy_edition_has_no_markers_and_the_row_still_goes(
    tmp_path: Path, erase_templates: SeedTemplates
) -> None:
    engine = erase_templates.community_engine(tmp_path)
    try:
        assert not inspect(engine).has_table("synthesis_markers")
        _seed(engine)

        assert delete_row_capturing(engine, _claim(engine)) == 1
    finally:
        engine.dispose()

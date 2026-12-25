"""``PgSynthesisRepository.exists`` on Postgres, the deleted case included (review LOW-5).

The synthesis handler asks it after the model call: a persona deleted while the model ran takes
its conversations with it, and nothing may then be written to the graph for them.

R9-352: the look also holds the conversation until the job commits, so a delete that lands
between the look and the marker waits and then removes the marker. "The other side is waiting"
is read from ``pg_stat_activity``, never assumed from time passing.
"""

from __future__ import annotations

import threading
import time
from typing import TYPE_CHECKING

import pytest
from persona_api.jobs.handlers.synthesis import PgSynthesisRepository, SynthesisJobPayload
from persona_api.services import chat_service, persona_service
from sqlalchemy import create_engine, text

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from sqlalchemy.engine import Connection, Engine

pytestmark = pytest.mark.integration

_OWNER = "user_exists"
_PERSONA = "persona_0e0e0e0e0e0e0e0e0e0e0e0e0e0e0e0e"
_CONVO = "conv_exists"
_PAYLOAD = SynthesisJobPayload(
    interaction_kind="conversation",
    interaction_id=_CONVO,
    persona_id=_PERSONA,
    high_water_mark=1,
)


def _exists(engine: Engine, payload: SynthesisJobPayload = _PAYLOAD) -> bool:
    with engine.connect() as conn:
        return PgSynthesisRepository().exists(conn, owner_id=_OWNER, payload=payload)


def _seed(engine: Engine) -> None:
    with engine.begin() as conn:
        conn.execute(text("INSERT INTO users (id, email) VALUES (:o, 'e@x.test')"), {"o": _OWNER})
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, 'x: 1')"),
            {"p": _PERSONA, "o": _OWNER},
        )
        conn.execute(
            text("INSERT INTO conversations (id, owner_id, persona_id) VALUES (:c, :o, :p)"),
            {"c": _CONVO, "o": _OWNER, "p": _PERSONA},
        )


def test_exists_until_the_persona_and_its_conversation_are_deleted(
    migrated_engine: Engine,
) -> None:
    _seed(migrated_engine)

    assert _exists(migrated_engine) is True
    assert _exists(migrated_engine, _PAYLOAD.model_copy(update={"interaction_id": "conv_x"})) is (
        False
    )

    with migrated_engine.begin() as conn:
        conn.execute(text("DELETE FROM personas WHERE id = :p"), {"p": _PERSONA})

    assert _exists(migrated_engine) is False, "the conversation went with its persona"


# --- a delete that lands between the look and the marker (R9-352) --------------------

_WAIT_S = 20.0
#: The waiting side's own name in ``pg_stat_activity``, and a bound on every wait.
_WAITER = "r9_352_waiter"
_GUARDED = f"-c application_name={_WAITER} -c lock_timeout=10s -c statement_timeout=20s"


@pytest.fixture
def waiter(migrated_engine: Engine, database_url: str) -> Iterator[Engine]:
    _seed(migrated_engine)
    engine = create_engine(database_url, connect_args={"options": _GUARDED})
    yield engine
    engine.dispose()


def _waiting_statement(observer: Engine) -> str:
    """The statement the waiting side is held in; fails when it never waits."""
    deadline = time.monotonic() + _WAIT_S
    while time.monotonic() < deadline:
        with observer.connect() as conn:
            waiting = conn.execute(
                text(
                    "SELECT query FROM pg_stat_activity "
                    "WHERE application_name = :a AND wait_event_type = 'Lock'"
                ),
                {"a": _WAITER},
            ).scalar()
        if waiting is not None:
            return str(waiting)
        time.sleep(0.02)
    pytest.fail("the other side never waited on a lock")


def _run_against(
    engine: Engine, held: Callable[[Connection], None], other: Callable[[], object]
) -> tuple[str, object]:
    """Run ``other`` while ``held``'s transaction is open; where it waited, and its answer."""
    outcome: list[object] = []

    def _other() -> None:
        try:
            outcome.append(other())
        except Exception as exc:  # noqa: BLE001 - the caller asserts on it
            outcome.append(exc)

    thread = threading.Thread(target=_other)
    with engine.begin() as conn:
        held(conn)
        thread.start()
        waited_in = _waiting_statement(engine)
    thread.join(_WAIT_S)
    assert not thread.is_alive(), "the other side never finished"
    return waited_in, outcome[0]


def _look_and_mark(conn: Connection) -> None:
    """The end of the job's transaction: the look, then the marker."""
    repository = PgSynthesisRepository()
    assert repository.exists(conn, owner_id=_OWNER, payload=_PAYLOAD)
    repository.advance(conn, owner_id=_OWNER, payload=_PAYLOAD, high_water_mark=1)


def _left(engine: Engine, table: str) -> int:
    with engine.connect() as conn:
        return int(conn.execute(text(f"SELECT count(*) FROM {table}")).scalar_one())  # noqa: S608


def test_a_conversation_delete_waits_for_the_marker_and_removes_it(
    migrated_engine: Engine, waiter: Engine
) -> None:
    _, answer = _run_against(
        migrated_engine,
        _look_and_mark,
        lambda: chat_service.delete_conversation(rls_engine=waiter, conversation_id=_CONVO),
    )

    assert answer == {}, answer
    assert _left(migrated_engine, "conversations") == 0
    assert _left(migrated_engine, "synthesis_markers") == 0


def test_the_look_waits_for_a_delete_that_came_first(
    migrated_engine: Engine, waiter: Engine
) -> None:
    def _delete(conn: Connection) -> None:
        conn.execute(text("DELETE FROM conversations WHERE id = :c"), {"c": _CONVO})

    _, answer = _run_against(migrated_engine, _delete, lambda: _exists(waiter))

    assert answer is False, answer


def test_a_persona_delete_waits_at_the_persona_not_at_its_conversations(
    migrated_engine: Engine, waiter: Engine
) -> None:
    """The order that rules out a deadlock: the delete holds nothing yet when it waits."""
    waited_in, answer = _run_against(
        migrated_engine,
        _look_and_mark,
        lambda: persona_service.delete_persona(
            rls_engine=waiter, persona_id=_PERSONA, owner_id=_OWNER
        ),
    )

    assert not isinstance(answer, Exception), answer
    assert "FROM personas" in waited_in
    assert "FOR UPDATE" in waited_in
    assert _left(migrated_engine, "personas") == 0

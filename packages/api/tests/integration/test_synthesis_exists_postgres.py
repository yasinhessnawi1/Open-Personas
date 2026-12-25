"""``PgSynthesisRepository.exists`` on Postgres, the deleted case included (review LOW-5).

The synthesis handler asks it after the model call: a persona deleted while the model ran takes
its conversations with it, and nothing may then be written to the graph for them.
"""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

import pytest
from persona_api.jobs.handlers.synthesis import PgSynthesisRepository, SynthesisJobPayload
from persona_api.services import chat_service
from sqlalchemy import text

if TYPE_CHECKING:
    from sqlalchemy.engine import Engine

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


def test_a_delete_after_the_look_waits_and_takes_the_marker_with_it(
    migrated_engine: Engine,
) -> None:
    """R9-352: the job looks, the user deletes the conversation, the job writes its marker.

    The delete runs in its own thread and must still be waiting when the job commits; it then
    deletes the marker, so none is left for a conversation that is gone."""
    _seed(migrated_engine)
    repo = PgSynthesisRepository()
    started = threading.Event()
    done = threading.Event()
    errors: list[Exception] = []

    def _delete() -> None:
        started.set()
        try:
            chat_service.delete_conversation(rls_engine=migrated_engine, conversation_id=_CONVO)
        except Exception as exc:  # noqa: BLE001 - asserted on below
            errors.append(exc)
        finally:
            done.set()

    thread = threading.Thread(target=_delete)
    with migrated_engine.begin() as job:
        assert repo.exists(job, owner_id=_OWNER, payload=_PAYLOAD) is True
        thread.start()
        assert started.wait(5)
        assert not done.wait(1), "the delete did not wait for the job"
        repo.advance(job, owner_id=_OWNER, payload=_PAYLOAD, high_water_mark=1)
    thread.join(30)

    assert not thread.is_alive()
    assert errors == []
    with migrated_engine.connect() as conn:
        left = conn.execute(
            text(
                "SELECT (SELECT count(*) FROM conversations WHERE id = :c), "
                "(SELECT count(*) FROM synthesis_markers WHERE interaction_id = :c)"
            ),
            {"c": _CONVO},
        ).one()
    assert tuple(left) == (0, 0)

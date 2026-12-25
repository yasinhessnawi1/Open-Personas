"""A task that stops on a question writes to the person (R9-421).

It used to stop in silence: no message and no bell entry, so the work stood still until
somebody happened to look. The hook is the real one the worker builds, on the community
engine, for a task made in the calendar, which has no conversation.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest
from persona.tasks import (
    Contract,
    Task,
    TaskCheckpoint,
    UpdateGranularity,
    UpdatePreference,
    WaitKind,
)
from persona_api.background import worker_root
from persona_api.config import Edition
from persona_api.db.community import create_community_schema, ensure_owner, make_community_engine
from persona_api.db.models import messages as messages_t
from persona_api.db.models import personas as personas_t
from persona_api.tasks.store import TaskStore
from persona_runtime.legs import LegDisposition, LegOutcome
from sqlalchemy import insert, select

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

_NOW = datetime(2026, 12, 25, 9, 0, tzinfo=UTC)
_OWNER = "user_q"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = make_community_engine(tmp_path / "q.db")
    create_community_schema(eng)
    ensure_owner(eng, owner_id=_OWNER, email="q@example.com")
    with eng.begin() as conn:
        conn.execute(
            insert(personas_t).values(id="p1", owner_id=_OWNER, yaml="identity:\n  name: Astrid\n")
        )
    yield eng
    eng.dispose()


async def _settle(
    engine: Engine, tmp_path: Path, *, questions: tuple[str, ...], disposition: LegDisposition
) -> list[str]:
    """Settle one step of a task that asked for quiet, and return the messages it sent."""
    tasks = TaskStore(engine)
    tasks.create(
        Task(
            id="t1",
            owner_id=_OWNER,
            persona_id="p1",
            contract=Contract(
                goal="book the dentist",
                updates=UpdatePreference(granularity=UpdateGranularity.QUIET),
            ),
            created_at=_NOW,
            updated_at=_NOW,
        )
    )
    task = tasks.start(_OWNER, "t1", now=_NOW)
    if disposition is LegDisposition.WAITING_USER:
        task = tasks.begin_wait(_OWNER, "t1", WaitKind.ON_USER, now=_NOW)
    publish = worker_root._build_milestone_hook(  # noqa: SLF001
        rls_engine=engine,
        memory_backend=MagicMock(),
        edition=Edition.community,
        audit_root=tmp_path,
    )
    assert publish is not None
    checkpoint = TaskCheckpoint(
        task_id="t1", leg_id="t1:0", checkpoint_seq=0, open_questions=questions, updated_at=_NOW
    )
    await publish(
        LegOutcome(
            task=task,
            checkpoint=checkpoint,
            run=None,
            disposition=disposition,
            box_limit=None,
            spend={},
        ),
        _NOW,
    )
    with engine.begin() as conn:
        return list(conn.execute(select(messages_t.c.content)).scalars())


@pytest.mark.asyncio
async def test_the_question_is_sent_even_to_someone_who_asked_for_quiet(
    engine: Engine, tmp_path: Path
) -> None:
    assert await _settle(
        engine,
        tmp_path,
        questions=("Which city?", "Which dentist, and which day?"),
        disposition=LegDisposition.WAITING_USER,
    ) == [
        'I have a question about "book the dentist":\n\nWhich dentist, and which day?\n\n'
        "Answer it on the task page and I'll carry on."
    ]


@pytest.mark.asyncio
async def test_a_stop_without_a_saved_question_still_says_that_it_waits(
    engine: Engine, tmp_path: Path
) -> None:
    (told,) = await _settle(engine, tmp_path, questions=(), disposition=LegDisposition.WAITING_USER)
    assert told.startswith("I need an answer from you before I can go on")


@pytest.mark.asyncio
async def test_a_step_that_goes_on_stays_quiet(engine: Engine, tmp_path: Path) -> None:
    assert (
        await _settle(
            engine,
            tmp_path,
            questions=("Which city?",),
            disposition=LegDisposition.CONTINUE,
        )
        == []
    )

"""What an owner takes out of a shared persona leaves the copy of someone who never writes."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from persona_api.background.worker_root import _shared_copy_hooks
from persona_api.config import APIConfig
from persona_api.services import shared_copy_sweep
from persona_api.services import shared_persona_service as service
from persona_api.services.shared_copy_sweep import REST_SECONDS, SharedCopySweep
from persona_api.services.shared_definition import shared_definition_of

sys.path.insert(0, str(Path(__file__).parent))
from _shared_seed import (  # noqa: E402
    MEMBER,
    MEMBERS_OWN,
    OTHER,
    OWNER,
    PERSONA,
    document,
    make_engine,
    run,
    scalar,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

_WITH_BEES = document(self_facts=[{"fact": "I keep bees."}])


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    found = make_engine(tmp_path)
    yield found
    found.dispose()


def _edit(engine: Engine, text: str, persona: str = PERSONA) -> None:
    run(engine, "UPDATE personas SET yaml = :y WHERE id = :p", y=text, p=persona)


def _copy(engine: Engine, member: str, *, owner: str = OWNER, persona: str = PERSONA) -> str:
    """A copy that had a turn since the owner wrote about the bees."""
    _edit(engine, _WITH_BEES, persona)
    service.start_sharing(engine, owner_id=owner, persona_id=persona, owner_name="Ada")
    token = service.create_invite(engine, owner_id=owner, persona_id=persona).token
    copy_id = service.accept_invite(engine, token=token, user_id=member, member_name="Bo")
    held = shared_definition_of(_WITH_BEES).revision
    run(engine, "UPDATE personas SET shared_revision = :r WHERE id = :p", r=held, p=copy_id)
    for kind, words in (
        ("identity", "Who knows bees"),
        ("self_facts", "I keep bees."),
        ("worldview", "On bees"),
        ("episodic", "said by the member"),
    ):
        run(engine, "INSERT INTO memory_chunks VALUES (:k, :p, :k, :t)", k=kind, p=copy_id, t=words)
    return copy_id


def _everything(engine: Engine) -> str:
    """The whole database as text, so no table is forgotten."""
    raw = engine.raw_connection()
    try:
        return "\n".join(raw.driver_connection.iterdump())  # type: ignore[union-attr]
    finally:
        raw.close()


def test_what_the_owner_took_out_is_nowhere_and_the_members_words_stay(engine: Engine) -> None:
    _copy(engine, MEMBER)
    _edit(engine, document())
    assert "bees" in _everything(engine)
    assert SharedCopySweep(engine)() == 1
    after = _everything(engine)
    assert "bees" not in after
    assert "said by the member" in after
    assert SharedCopySweep(engine)() == 0, "a copy that waits for its next turn is done"
    assert _everything(engine) == after


def test_a_copy_that_is_up_to_date_is_not_touched(engine: Engine) -> None:
    _copy(engine, MEMBER)
    before = _everything(engine)
    assert SharedCopySweep(engine)() == 0
    assert _everything(engine) == before


def test_a_text_that_changes_again_before_the_next_turn_leaves_too(engine: Engine) -> None:
    _copy(engine, MEMBER)
    for words in ("I keep goats.", "I sail."):
        _edit(engine, document(self_facts=[{"fact": words}]))
        assert SharedCopySweep(engine)() == 1
    assert "goats" not in _everything(engine)


def test_what_a_take_over_that_died_left_behind_leaves_too(engine: Engine) -> None:
    """It had marked the copy and written some of the bees; the owner then took them out again."""
    copy_id = _copy(engine, MEMBER)
    now = shared_definition_of(document()).document
    held = "UPDATE personas SET yaml = :y, shared_revision = '' WHERE id = :p"
    run(engine, held, y=now, p=copy_id)
    _edit(engine, document())
    assert SharedCopySweep(engine)() == 1
    after = _everything(engine)
    assert "bees" not in after
    assert "said by the member" in after
    assert SharedCopySweep(engine)() == 0


@pytest.mark.parametrize("broken", [PERSONA, MEMBERS_OWN])
def test_one_bad_copy_does_not_stop_the_others(engine: Engine, broken: str) -> None:
    """Whichever of the two is looked at first."""
    copies = {
        PERSONA: _copy(engine, OTHER),
        MEMBERS_OWN: _copy(engine, OTHER, owner=MEMBER, persona=MEMBERS_OWN),
    }
    for persona in copies:
        _edit(engine, "- not a persona" if persona == broken else document(), persona)
    assert SharedCopySweep(engine)() == 1
    for persona, copy_id in copies.items():
        held = scalar(engine, "SELECT yaml FROM personas WHERE id = :p", p=copy_id)
        kinds = "SELECT count(*) FROM memory_chunks WHERE persona_id = :p"
        assert ("bees" in str(held)) is (persona == broken)
        assert scalar(engine, kinds, p=copy_id) == (4 if persona == broken else 1)


def test_every_copy_gets_its_turn_and_then_it_rests(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(shared_copy_sweep, "COPIES_PER_CALL", 1)
    now = 0.0
    sweep = SharedCopySweep(engine, clock=lambda: now)
    _copy(engine, MEMBER)
    _copy(engine, OTHER)
    _edit(engine, document())
    assert [sweep() for _ in range(3)] == [1, 1, 0]
    _edit(engine, document(self_facts=[{"fact": "I sail."}]))
    assert sweep() == 0, "it rests between two rounds"
    now = REST_SECONDS
    assert [sweep() for _ in range(3)] == [1, 1, 0]


def test_nothing_runs_with_sharing_off(engine: Engine) -> None:
    assert _shared_copy_hooks(APIConfig(), engine) == ()
    on = APIConfig(shared_personas_enabled=True)
    assert _shared_copy_hooks(on, None) == ()
    [hook] = _shared_copy_hooks(on, engine)
    assert isinstance(hook, SharedCopySweep)

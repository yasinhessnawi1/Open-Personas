"""A turn with a shared persona: allowed again on every call, and with the newest definition."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

import pytest
from persona_api.errors import SensitiveDataAnswerRequiredError, SharingEndedError
from persona_api.services import shared_persona_service as service
from persona_api.services.shared_turns import SharedTurns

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

    from persona.schema.persona import Persona
    from sqlalchemy import Engine


class _Factory:
    """Says which door was used, and keeps every definition taken over."""

    def __init__(self) -> None:
        self.taken: list[Persona] = []
        self.fail = False

    def build_turn_preparer(self, persona_id: str, **_: object) -> Any:  # noqa: ANN401
        return ("own", persona_id)

    def episodic_store_for(self, persona_id: str) -> Any:  # noqa: ANN401
        return ("own", persona_id)

    def build_shared_turn_preparer(self, copy_id: str, *, own_turns: object = ()) -> Any:  # noqa: ANN401
        return ("shared", copy_id, own_turns)

    def shared_episodic_store_for(self, copy_id: str) -> Any:  # noqa: ANN401
        return ("shared", copy_id)

    def replace_shared_definition(self, persona: Persona) -> None:
        if self.fail:
            msg = "the process died"
            raise RuntimeError(msg)
        self.taken.append(persona)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    found = make_engine(tmp_path)
    yield found
    found.dispose()


@pytest.fixture
def factory() -> _Factory:
    return _Factory()


@pytest.fixture
def turns(engine: Engine, factory: _Factory) -> SharedTurns:
    return SharedTurns(platform=engine, engine=engine, factory=factory)


@pytest.fixture
def copy_id(engine: Engine) -> str:
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    token = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token
    return service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")


def test_a_persons_own_persona_goes_through_untouched(
    turns: SharedTurns, factory: _Factory
) -> None:
    with turns.source_for(MEMBER, MEMBERS_OWN) as source:
        assert source is factory
    assert factory.taken == []


def test_a_copy_is_taken_over_once_and_uses_the_shared_doors(
    turns: SharedTurns, factory: _Factory, copy_id: str
) -> None:
    for _ in range(2):
        with turns.source_for(MEMBER, copy_id) as source:
            assert source.build_turn_preparer(copy_id, own_turns={"t"}) == (
                "shared",
                copy_id,
                {"t"},
            )
            assert source.episodic_store_for(copy_id) == ("shared", copy_id)
    [taken] = factory.taken
    assert (taken.persona_id, taken.owner_id) == (copy_id, MEMBER)


def test_an_edit_by_the_owner_arrives_with_the_next_turn(
    engine: Engine, turns: SharedTurns, factory: _Factory, copy_id: str
) -> None:
    for facts in ([{"fact": "I like maps."}], []):
        run(
            engine,
            "UPDATE personas SET yaml = :y WHERE id = :p",
            y=document(self_facts=facts),
            p=PERSONA,
        )
        with turns.source_for(MEMBER, copy_id):
            assert [f.fact for f in factory.taken[-1].self_facts] == [f["fact"] for f in facts]
    stored = str(scalar(engine, "SELECT yaml FROM personas WHERE id = :p", p=copy_id))
    assert "maps" not in stored


def test_an_edit_during_a_take_over_reaches_the_same_turn(
    engine: Engine,
    turns: SharedTurns,
    factory: _Factory,
    copy_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The owner's text is read again afterwards, so an older one cannot be what is left."""
    edits = [document(self_facts=[{"fact": "I like maps."}])]

    def take(persona: Persona) -> None:
        factory.taken.append(persona)
        while edits:
            run(engine, "UPDATE personas SET yaml = :y WHERE id = :p", y=edits.pop(), p=PERSONA)

    monkeypatch.setattr(factory, "replace_shared_definition", take)
    with turns.source_for(MEMBER, copy_id):
        assert [len(t.self_facts) for t in factory.taken] == [0, 1]
    assert "maps" in str(scalar(engine, "SELECT yaml FROM personas WHERE id = :p", p=copy_id))


def test_a_take_over_that_dies_is_done_again(
    engine: Engine, turns: SharedTurns, factory: _Factory, copy_id: str
) -> None:
    factory.fail = True
    with pytest.raises(RuntimeError), turns.source_for(MEMBER, copy_id):
        pytest.fail("no turn on a half-written copy")
    assert scalar(engine, "SELECT shared_revision FROM personas WHERE id = :p", p=copy_id) == ""
    factory.fail = False
    with turns.source_for(MEMBER, copy_id):
        assert len(factory.taken) == 1


def test_a_take_over_that_dies_is_done_again_when_the_owner_puts_the_old_text_back(
    engine: Engine, turns: SharedTurns, factory: _Factory, copy_id: str
) -> None:
    """The stores were touched, so the copy must not count as having the text it had before."""
    with turns.source_for(MEMBER, copy_id):
        pass
    edit = "UPDATE personas SET yaml = :y WHERE id = :p"
    before = scalar(engine, "SELECT yaml FROM personas WHERE id = :p", p=PERSONA)
    run(engine, edit, y=document(self_facts=[{"fact": "I like maps."}]), p=PERSONA)
    factory.fail = True
    with pytest.raises(RuntimeError), turns.source_for(MEMBER, copy_id):
        pytest.fail("no turn on a half-written copy")
    run(engine, edit, y=before, p=PERSONA)
    factory.fail = False
    with turns.source_for(MEMBER, copy_id):
        assert [len(taken.self_facts) for taken in factory.taken] == [0, 0]


@pytest.mark.parametrize("how", ["removed", "left", "stopped"])
def test_every_call_after_the_end_is_refused(
    engine: Engine, turns: SharedTurns, factory: _Factory, copy_id: str, how: str
) -> None:
    with turns.source_for(MEMBER, copy_id):
        pass
    share = service.share_of(engine, owner_id=OWNER, persona_id=PERSONA)
    assert share is not None
    if how == "removed":
        service.remove_member(
            engine, owner_id=OWNER, persona_id=PERSONA, membership_id=share.members[0].id
        )
    elif how == "left":
        service.leave(engine, user_id=MEMBER, copy_id=copy_id)
    else:
        service.stop_sharing(engine, owner_id=OWNER, persona_id=PERSONA)
    with pytest.raises(SharingEndedError), turns.source_for(MEMBER, copy_id):
        pytest.fail("a turn after the end")
    assert len(factory.taken) == 1
    assert [p.id for p in turns.with_shared(MEMBER, [])] == []


def test_somebody_else_cannot_use_a_members_copy(turns: SharedTurns, copy_id: str) -> None:
    """SQLite has no row level security, so this is the membership check alone."""
    for someone in (OWNER, OTHER):
        with pytest.raises(SharingEndedError), turns.source_for(someone, copy_id):
            pytest.fail("a turn with somebody else's copy")


def test_the_list_marks_the_same_shared_persona_for_everyone(
    engine: Engine, turns: SharedTurns, copy_id: str
) -> None:
    share = service.share_of(engine, owner_id=OWNER, persona_id=PERSONA)
    assert share is not None
    [owners] = turns.with_shared(OWNER, [{"id": PERSONA, "name": "Astrid", "role": "guide"}])
    assert (owners.id, owners.share_id) == (PERSONA, share.share_id)
    own, shared = turns.with_shared(MEMBER, [{"id": MEMBERS_OWN, "name": "Astrid", "role": "r"}])
    assert own.share_id is None
    assert (shared.id, shared.share_id) == (copy_id, share.share_id)


@pytest.mark.parametrize("persona", [MEMBERS_OWN, "the copy"])
def test_no_turn_before_the_question_is_answered(
    engine: Engine, turns: SharedTurns, copy_id: str, persona: str
) -> None:
    pid = copy_id if persona == "the copy" else persona
    run(engine, "UPDATE users SET sensitive_data_consent = NULL WHERE id = :u", u=MEMBER)
    with pytest.raises(SensitiveDataAnswerRequiredError), turns.source_for(MEMBER, pid):
        pytest.fail("a turn before the answer")
    # "Not now" is an answer too, as in the web app.
    run(engine, "UPDATE users SET sensitive_data_consent = 'declined' WHERE id = :u", u=MEMBER)
    with turns.source_for(MEMBER, pid):
        pass

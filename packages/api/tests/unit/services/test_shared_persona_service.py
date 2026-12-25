"""Who may use a shared persona: starting, inviting, joining and ending it."""

from __future__ import annotations

import json
import sys
import uuid
from datetime import UTC, datetime, timedelta
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from persona.errors import PersonaNotFoundError
from persona_api.errors import (
    InviteInvalidError,
    OwnInviteError,
    SensitiveDataAnswerRequiredError,
    SharedPersonaNotFoundError,
    ShareLimitError,
)
from persona_api.services import persona_service
from persona_api.services import shared_persona_service as service
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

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

    from sqlalchemy import Connection, Engine


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    found = make_engine(tmp_path)
    yield found
    found.dispose()


def _invite(engine: Engine) -> str:
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    return service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token


def _join(engine: Engine, user: str = MEMBER, name: str = "Bo") -> str:
    return service.accept_invite(engine, token=_invite(engine), user_id=user, member_name=name)


def _share(engine: Engine) -> service.PersonaShare:
    found = service.share_of(engine, owner_id=OWNER, persona_id=PERSONA)
    assert found is not None
    return found


# --- the owner ------------------------------------------------------------------------------


def test_the_owner_sees_the_name_and_the_day_and_nothing_else(engine: Engine) -> None:
    copy_id = _join(engine)
    share = _share(engine)
    [member] = share.model_dump()["members"]
    assert set(member) == {"id", "name", "joined_at"}
    assert member["name"] == "Bo"
    shown = share.model_dump_json()
    assert MEMBER not in shown
    assert copy_id not in shown


@pytest.mark.parametrize("stranger", [MEMBER, OTHER])
def test_nobody_else_can_share_look_or_invite(engine: Engine, stranger: str) -> None:
    _join(engine)
    mine = {"owner_id": stranger, "persona_id": PERSONA}
    with pytest.raises(PersonaNotFoundError):
        service.start_sharing(engine, **mine, owner_name="x")
    with pytest.raises(PersonaNotFoundError):
        service.share_of(engine, **mine)
    with pytest.raises(PersonaNotFoundError):
        service.stop_sharing(engine, **mine)
    with pytest.raises(SharedPersonaNotFoundError):
        service.create_invite(engine, **mine)
    with pytest.raises(SharedPersonaNotFoundError):
        service.remove_member(engine, **mine, membership_id=_share(engine).members[0].id)
    assert len(_share(engine).members) == 1


def test_a_copy_cannot_be_shared_onward(engine: Engine) -> None:
    copy_id = _join(engine)
    with pytest.raises(PersonaNotFoundError):
        service.start_sharing(engine, owner_id=MEMBER, persona_id=copy_id, owner_name="Bo")


def test_one_owner_cannot_remove_from_or_cancel_in_anothers_share(engine: Engine) -> None:
    _join(engine)
    token = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    member = _share(engine).members[0].id
    service.start_sharing(engine, owner_id=MEMBER, persona_id=MEMBERS_OWN, owner_name="Bo")
    theirs = {"owner_id": MEMBER, "persona_id": MEMBERS_OWN}
    service.remove_member(engine, **theirs, membership_id=member)
    service.cancel_invite(engine, **theirs, invite_id=token.id)
    assert len(_share(engine).members) == 1
    assert len(_share(engine).invites) == 1


def test_sharing_again_changes_the_name_and_keeps_the_share(engine: Engine) -> None:
    _join(engine)
    before = _share(engine)
    after = service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada L")
    assert after.owner_name == "Ada L"
    assert (after.share_id, after.members) == (before.share_id, before.members)


def test_open_invites_are_capped(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service, "MAX_OPEN_INVITES", 1)
    _invite(engine)
    with pytest.raises(ShareLimitError):
        service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    run(engine, "UPDATE persona_share_invites SET expires_at = '2020-01-01 00:00:00.000000'")
    assert _share(engine).invites == [], "an expired one is not open"
    made = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    assert [open_one.id for open_one in _share(engine).invites] == [made.id]


def test_an_invite_works_for_seven_days(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    made_at = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(service, "_now", lambda: made_at)
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    invite = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    assert invite.expires_at == made_at + timedelta(days=7)
    last = made_at + timedelta(days=7, seconds=-1)
    monkeypatch.setattr(service, "_now", lambda: last)
    service.look_at_invite(engine, token=invite.token, user_id=MEMBER)
    monkeypatch.setattr(service, "_now", lambda: last + timedelta(seconds=1))
    with pytest.raises(InviteInvalidError):
        service.look_at_invite(engine, token=invite.token, user_id=MEMBER)


def test_each_list_is_by_time_and_then_by_id(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same at every read, also for two of one moment. Here what is made later sorts first."""
    falling = count(2**127, -1)
    monkeypatch.setattr(uuid, "uuid4", lambda: uuid.UUID(int=next(falling)))
    service.start_sharing(engine, owner_id=MEMBER, persona_id=MEMBERS_OWN, owner_name="Bo")
    second = service.create_invite(engine, owner_id=MEMBER, persona_id=MEMBERS_OWN).token
    _join(engine)
    _join(engine, OTHER, "Cy")
    service.accept_invite(engine, token=second, user_id=OTHER, member_name="Cy")
    for _ in range(2):
        service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    for column, read in (
        ("persona_share_members SET joined_at", lambda: _share(engine).members),
        ("persona_share_invites SET created_at", lambda: _share(engine).invites),
        ("personas SET created_at", lambda: service.list_shared_with(engine, user_id=OTHER)),
    ):
        run(engine, f"UPDATE {column} = '2026-01-02 00:00:00.000000'")
        low, high = (row.id for row in read())
        assert low < high, column
        run(engine, f"UPDATE {column} = '2026-01-01 00:00:00.000000' WHERE id = :i", i=high)
        assert [row.id for row in read()] == [high, low], column


# --- the invite -----------------------------------------------------------------------------


def test_the_token_is_stored_as_a_hash_only(engine: Engine) -> None:
    token = _invite(engine)
    assert len(token) >= 43  # noqa: PLR2004 - 256 bits in base64
    stored = str(scalar(engine, "SELECT token_hash FROM persona_share_invites"))
    assert token not in stored
    assert "token" not in _share(engine).model_dump()["invites"][0]


def test_wrong_used_canceled_and_expired_read_the_same(engine: Engine) -> None:
    used = _invite(engine)
    service.accept_invite(engine, token=used, user_id=MEMBER, member_name="Bo")
    canceled = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA)
    service.cancel_invite(engine, owner_id=OWNER, persona_id=PERSONA, invite_id=canceled.id)
    expired = _invite(engine)
    run(engine, "UPDATE persona_share_invites SET expires_at = '2020-01-01 00:00:00.000000'")
    answers = set()
    for token in ("wrong", used, canceled.token, expired):
        with pytest.raises(InviteInvalidError) as looked:
            service.look_at_invite(engine, token=token, user_id=OTHER)
        with pytest.raises(InviteInvalidError) as accepted:
            service.accept_invite(engine, token=token, user_id=OTHER, member_name="x")
        for refused in (looked, accepted):
            answers.add((refused.value.message, str(refused.value.context)))
    assert len(answers) == 1
    assert len(_share(engine).members) == 1


def test_looking_says_what_it_is_and_changes_nothing(engine: Engine) -> None:
    token = _invite(engine)
    for _ in range(2):
        seen = service.look_at_invite(engine, token=token, user_id=MEMBER)
    assert seen.model_dump() == {
        "persona_name": "Astrid",
        "persona_role": "guide",
        "shared_by": "Ada",
        "already_joined": False,
    }
    assert _share(engine).members == []
    assert len(_share(engine).invites) == 1


def test_an_invite_lets_one_person_in(engine: Engine) -> None:
    token = _invite(engine)
    copy_id = service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")
    with pytest.raises(InviteInvalidError):
        service.accept_invite(engine, token=token, user_id=OTHER, member_name="Cy")
    # The same person again: a lost answer or a double click.
    again = service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")
    assert again == copy_id
    assert service.look_at_invite(engine, token=token, user_id=MEMBER).already_joined


def test_an_invite_somebody_else_used_a_moment_before_lets_nobody_in(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other person's accept ends between this one's look at the token and its lock."""
    token = _invite(engine)
    lock_the_share = service._share_row  # noqa: SLF001

    def after_the_other(conn: Connection, share_id: str, *, lock: bool = False) -> object:
        conn.execute(text("DELETE FROM persona_share_invites"))
        return lock_the_share(conn, share_id, lock=lock)

    monkeypatch.setattr(service, "_share_row", after_the_other)
    with pytest.raises(InviteInvalidError):
        service.accept_invite(engine, token=token, user_id=OTHER, member_name="Cy")
    assert service.list_shared_with(engine, user_id=OTHER) == []
    assert _share(engine).members == []


def test_a_member_does_not_use_up_somebody_elses_invite(engine: Engine) -> None:
    _join(engine)
    second = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token
    service.accept_invite(engine, token=second, user_id=MEMBER, member_name="Bo")
    service.accept_invite(engine, token=second, user_id=OTHER, member_name="Cy")
    assert sorted(m.name for m in _share(engine).members) == ["Bo", "Cy"]


def test_the_owner_cannot_use_their_own_invite_up(engine: Engine) -> None:
    token = _invite(engine)
    with pytest.raises(OwnInviteError):
        service.look_at_invite(engine, token=token, user_id=OWNER)
    with pytest.raises(OwnInviteError):
        service.accept_invite(engine, token=token, user_id=OWNER, member_name="x")
    assert len(_share(engine).invites) == 1


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param("sensitive_data_consent = NULL", id="never asked"),
        pytest.param("sensitive_data_consent_version = 'older'", id="an older wording"),
    ],
)
def test_joining_needs_an_answer_about_sensitive_information(engine: Engine, answer: str) -> None:
    token = _invite(engine)
    run(engine, f"UPDATE users SET {answer} WHERE id = :u", u=MEMBER)
    with pytest.raises(SensitiveDataAnswerRequiredError):
        service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")
    assert len(_share(engine).invites) == 1, "the invite is still good once they answered"


def test_members_are_capped_and_the_invite_survives(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service, "MAX_MEMBERS", 0)
    with pytest.raises(ShareLimitError):
        _join(engine)
    assert len(_share(engine).invites) == 1


# --- the copy -------------------------------------------------------------------------------


def test_a_copy_is_not_one_of_the_members_own_personas(engine: Engine) -> None:
    copy_id = _join(engine)
    own = persona_service.list_personas(rls_engine=engine, limit=50, offset=0)
    assert copy_id not in {row["id"] for row in own}
    with pytest.raises(PersonaNotFoundError):
        persona_service.get_persona(rls_engine=engine, persona_id=copy_id)
    assert scalar(engine, "SELECT initiative_dial FROM personas WHERE id = :p", p=copy_id) == "off"


def test_each_person_lists_their_own_copies_only(engine: Engine) -> None:
    copy_id = _join(engine)
    [mine] = service.list_shared_with(engine, user_id=MEMBER)
    assert (mine.id, mine.active, mine.shared_by, mine.name) == (copy_id, True, "Ada", "Astrid")
    assert mine.share_id == _share(engine).share_id
    assert service.list_shared_with(engine, user_id=OTHER) == []
    assert service.list_shared_with(engine, user_id=OWNER) == []


def _rename(engine: Engine) -> None:
    """The owner edits the persona. The copies still hold the text from before."""
    edited = document(identity={"name": "Kai", "role": "sailor", "background": "b"})
    run(engine, "UPDATE personas SET yaml = :y WHERE id = :p", y=edited, p=PERSONA)


def test_a_name_the_owner_took_out_is_no_longer_listed(engine: Engine) -> None:
    """The copy's own text is as old as the member's last turn; the list does not read it."""
    copy_id = _join(engine)
    _rename(engine)
    [mine] = service.list_shared_with(engine, user_id=MEMBER)
    assert (mine.id, mine.name, mine.role) == (copy_id, "Kai", "sailor")


# --- ending it ------------------------------------------------------------------------------


def _remember(engine: Engine, copy_id: str) -> None:
    for kind in ("identity", "self_facts", "worldview", "episodic"):
        run(engine, "INSERT INTO memory_chunks VALUES (:k, :p, :k, 'x')", k=kind, p=copy_id)


def _kinds(engine: Engine, copy_id: str) -> str:
    return str(
        scalar(
            engine, "SELECT group_concat(kind) FROM memory_chunks WHERE persona_id = :p", p=copy_id
        )
    )


@pytest.mark.parametrize("how", ["removed", "left", "stopped", "erased"])
def test_an_ended_copy_keeps_the_members_words_and_nothing_of_the_owners(
    engine: Engine, how: str
) -> None:
    copy_id = _join(engine)
    other_copy = _join(engine, OTHER, "Cy")
    _remember(engine, copy_id)
    _remember(engine, other_copy)
    _rename(engine)  # and nobody talked to it since
    owners = {"owner_id": OWNER, "persona_id": PERSONA}
    if how == "removed":
        [bo] = [m for m in _share(engine).members if m.name == "Bo"]
        service.remove_member(engine, **owners, membership_id=bo.id)
    elif how == "left":
        service.leave(engine, user_id=MEMBER, copy_id=copy_id)
    elif how == "stopped":
        service.stop_sharing(engine, **owners)
    else:
        assert service.end_sharing_of(engine, **owners) == {
            "shares": 1,
            "copies": 2,
            "memberships": 0,
        }
    document = str(scalar(engine, "SELECT yaml FROM personas WHERE id = :p", p=copy_id))
    assert "harbour" not in document
    assert "Astrid" not in document
    assert _kinds(engine, copy_id) == "episodic"
    [mine] = service.list_shared_with(engine, user_id=MEMBER)
    assert (mine.active, mine.name, mine.shared_by) == (False, "Kai", None)
    everyone_out = how in ("stopped", "erased")
    assert _kinds(engine, other_copy) == (
        "episodic" if everyone_out else "identity,self_facts,worldview,episodic"
    )
    assert scalar(engine, "SELECT count(*) FROM persona_shares") == (0 if everyone_out else 1)
    if everyone_out:
        assert scalar(engine, "SELECT count(*) FROM persona_share_invites") == 0


def test_ending_it_again_finds_nothing_to_do(engine: Engine) -> None:
    """The owner's persona cannot go before the last copy is closed. After that it may."""
    copy_id = _join(engine)
    owners = {"owner_id": OWNER, "persona_id": PERSONA}
    delete_it = "DELETE FROM personas WHERE id = :p"
    with pytest.raises(IntegrityError):
        run(engine, delete_it, p=PERSONA)
    with pytest.raises(IntegrityError):
        run(engine, "DELETE FROM users WHERE id = :u", u=OWNER)
    [member] = _share(engine).members
    for _ in range(2):
        service.remove_member(engine, **owners, membership_id=member.id)
    for _ in range(2):
        service.stop_sharing(engine, **owners)
    run(engine, delete_it, p=PERSONA)
    nothing = {"shares": 0, "copies": 0, "memberships": 0}
    assert service.end_sharing_of(engine, **owners) == nothing
    service.leave(engine, user_id=MEMBER, copy_id=copy_id)
    [mine] = service.list_shared_with(engine, user_id=MEMBER)
    assert (mine.id, mine.active, mine.name) == (copy_id, False, "Astrid")


def test_each_end_is_on_record_once_with_ids_only(engine: Engine) -> None:
    """In the log of the person who did it. Doing it a second time changes nothing."""
    copy_id, other_copy = _join(engine), _join(engine, OTHER, "Cy")
    owners = {"owner_id": OWNER, "persona_id": PERSONA}
    [bo] = [m for m in _share(engine).members if m.name == "Bo"]
    for _ in range(2):
        service.remove_member(engine, **owners, membership_id=bo.id)
        service.leave(engine, user_id=OTHER, copy_id=other_copy)
    for _ in range(2):
        service.stop_sharing(engine, **owners)

    def recorded(column: str, action: str, user: str) -> object:
        query = f"SELECT group_concat({column}) FROM audit_log WHERE action = :a AND user_id = :u"
        return scalar(engine, query, a=action, u=user)

    assert recorded("target", "persona.unshare_member", OWNER) == PERSONA
    assert recorded("target", "shared_persona.leave", OTHER) == other_copy
    assert recorded("target", "persona.unshare", OWNER) == PERSONA
    # The same id at both ends says whose access it was; the owner's entry holds nothing else.
    assert recorded("target", "shared_persona.join", MEMBER) == copy_id
    removed = recorded("metadata", "persona.unshare_member", OWNER)
    assert removed == recorded("metadata", "shared_persona.join", MEMBER)
    assert json.loads(str(removed)) == {"membership": bo.id}


def test_only_the_member_can_leave(engine: Engine) -> None:
    copy_id = _join(engine)
    for someone in (OWNER, OTHER):
        with pytest.raises(SharedPersonaNotFoundError):
            service.leave(engine, user_id=someone, copy_id=copy_id)
    with pytest.raises(SharedPersonaNotFoundError):
        service.leave(engine, user_id=MEMBER, copy_id=MEMBERS_OWN)
    assert len(_share(engine).members) == 1


def test_a_removed_person_cannot_come_back_with_the_old_link(engine: Engine) -> None:
    token = _invite(engine)
    service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")
    service.remove_member(
        engine, owner_id=OWNER, persona_id=PERSONA, membership_id=_share(engine).members[0].id
    )
    with pytest.raises(InviteInvalidError):
        service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")


def test_coming_back_with_a_new_invite_returns_the_old_copy(engine: Engine) -> None:
    copy_id = _join(engine)
    _remember(engine, copy_id)
    service.leave(engine, user_id=MEMBER, copy_id=copy_id)
    assert _join(engine) == copy_id
    assert _kinds(engine, copy_id) == "episodic"
    assert scalar(engine, "SELECT shared_revision FROM personas WHERE id = :p", p=copy_id) == ""


def test_a_copy_being_erased_ends_its_membership(engine: Engine) -> None:
    copy_id = _join(engine)
    for expected in (1, 0):  # and again, as a resumed erasure does
        ended = service.end_sharing_of(engine, owner_id=MEMBER, persona_id=copy_id)
        assert ended == {"shares": 0, "copies": 0, "memberships": expected}
    assert _share(engine).members == []

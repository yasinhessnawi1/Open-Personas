"""Sharing a persona with named people: who may use it, and ending that.

A share is a persona its owner lets others use through the Claude connector. A member is a person
with an account who opened a one-time invite and said yes. Each member gets a copy, a ``personas``
row of their own that follows the owner's definition (:mod:`persona_api.services.shared_turns`).

**What the owner learns.** The name a member chose to show, and the day they joined. Not the
member's account, not the copy's id, no count and no last use: those are not returned here, and
the last two are not stored anywhere.

**Which engine.** Every function takes the platform engine, which row level security does not
hold back, because each step touches rows of two people: the owner's share and the member's copy.
So each statement names whose rows it means, from the signed-in user id the route passes in. The
app role cannot write these tables at all (migration 075).

**Ending a membership** deletes the member row and, in the same transaction, empties the copy: its
document keeps the name only, and its facts and views go. What the member told the persona is
theirs and stays until they delete it. A turn in flight holds the member row, so it is finished
before the row goes, or it starts afterwards and is refused.

**Locks.** Always the share first, then member rows in id order, then the copy. So two of these
never wait for each other in a circle.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from persona.errors import PersonaNotFoundError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import and_, delete, func, insert, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError

from persona_api.db.models import (
    memory_chunks,
    persona_complete,
    persona_share_invites,
    persona_share_members,
    persona_shares,
    personas,
    shared_copy,
    users,
)
from persona_api.errors import (
    InviteInvalidError,
    OwnInviteError,
    SensitiveDataAnswerRequiredError,
    SharedPersonaNotFoundError,
    ShareLimitError,
)
from persona_api.sensitive_data import CURRENT_SENSITIVE_DATA_VERSION
from persona_api.services import audit_service
from persona_api.services.shared_definition import (
    NOT_INDEXED,
    closed_document,
    name_and_role,
    shared_definition_of,
)
from persona_api.workspace_paths import new_persona_id

if TYPE_CHECKING:
    from sqlalchemy import ColumnElement, Engine
    from sqlalchemy.engine import Connection, Row

__all__ = [
    "AUTHORED_KINDS",
    "INVITE_LIFETIME",
    "MAX_MEMBERS",
    "MAX_OPEN_INVITES",
    "PersonaInvitePreview",
    "NewPersonaShareInvite",
    "PersonaShareInvite",
    "PersonaShare",
    "PersonaShareMember",
    "SharedPersona",
    "accept_invite",
    "answered_sensitive_data",
    "cancel_invite",
    "create_invite",
    "end_sharing_of",
    "leave",
    "list_shared_with",
    "look_at_invite",
    "remove_member",
    "share_of",
    "start_sharing",
    "stop_sharing",
]

#: How long an invite can be used.
INVITE_LIFETIME = timedelta(days=7)

#: Enough for a team, and few enough that closing them all fits in one transaction.
MAX_MEMBERS = 100
MAX_OPEN_INVITES = 50

#: The kinds of memory a copy gets from its definition. The rest is the member's own.
AUTHORED_KINDS = ("identity", "self_facts", "worldview")

_shares = persona_shares.c
_members = persona_share_members.c
_invites = persona_share_invites.c


class _Out(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class PersonaShareMember(_Out):
    """One person who joined, as the owner sees them. ``id`` names the membership only."""

    id: str
    name: str
    joined_at: datetime


class PersonaShareInvite(_Out):
    """An invite nobody has used yet. Its token is not here: it is shown once."""

    id: str
    created_at: datetime
    expires_at: datetime


class PersonaShare(_Out):
    """A shared persona, as its owner sees it."""

    share_id: str
    owner_name: str
    members: list[PersonaShareMember]
    invites: list[PersonaShareInvite]


class NewPersonaShareInvite(_Out):
    """A new invite with its token, the only time anyone can read it."""

    id: str
    token: str
    expires_at: datetime


class PersonaInvitePreview(_Out):
    """What someone would join."""

    persona_name: str
    persona_role: str
    shared_by: str
    already_joined: bool


class SharedPersona(_Out):
    """A persona somebody shared with this person. Not ``active``: the sharing has ended."""

    id: str
    share_id: str
    active: bool
    shared_by: str | None
    joined_at: datetime | None
    name: str
    role: str


# --- the owner ------------------------------------------------------------------------------


def start_sharing(
    engine: Engine, *, owner_id: str, persona_id: str, owner_name: str
) -> PersonaShare:
    """Share a persona, or change the name its owner is shown by. 404 on one not the caller's.

    A member's copy is not a complete persona to any owner-facing read, so it is a 404 as well:
    what was shared with somebody cannot be shared onward.
    """
    with engine.begin() as conn:
        _require_own_persona(conn, owner_id=owner_id, persona_id=persona_id)
        values = {"id": f"share_{uuid.uuid4().hex}", "persona_id": persona_id}
        try:
            conn.execute(
                pg_insert(persona_shares)
                .values(**values, owner_id=owner_id, owner_name=owner_name)
                .on_conflict_do_update(
                    index_elements=["persona_id"], set_={"owner_name": owner_name}
                )
            )
        except IntegrityError:
            # Erased between the look and the insert.
            raise _persona_not_found(persona_id) from None
        audit_service.record_in(conn, user_id=owner_id, action="persona.share", target=persona_id)
    found = share_of(engine, owner_id=owner_id, persona_id=persona_id)
    if found is None:
        raise _persona_not_found(persona_id)
    return found


def share_of(engine: Engine, *, owner_id: str, persona_id: str) -> PersonaShare | None:
    """The share of the caller's persona, or ``None`` when it is not shared."""
    with engine.connect() as conn:
        _require_own_persona(conn, owner_id=owner_id, persona_id=persona_id)
        share = conn.execute(
            select(_shares.id, _shares.owner_name).where(
                _shares.persona_id == persona_id, _shares.owner_id == owner_id
            )
        ).first()
        if share is None:
            return None
        members = conn.execute(
            select(_members.id, _members.member_name.label("name"), _members.joined_at)
            .where(_members.share_id == share.id)
            .order_by(_members.joined_at, _members.id)
        ).mappings()
        invites = conn.execute(
            select(_invites.id, _invites.created_at, _invites.expires_at)
            .where(_invites.share_id == share.id, _invites.expires_at > _now())
            .order_by(_invites.created_at, _invites.id)
        ).mappings()
        return PersonaShare(
            share_id=share.id,
            owner_name=share.owner_name,
            members=[PersonaShareMember(**m) for m in members],
            invites=[PersonaShareInvite(**i) for i in invites],
        )


def stop_sharing(engine: Engine, *, owner_id: str, persona_id: str) -> None:
    """End the sharing for everyone. Nothing to do when it is not shared."""
    with engine.begin() as conn:
        _require_own_persona(conn, owner_id=owner_id, persona_id=persona_id)
        if _close_share(conn, owner_id=owner_id, persona_id=persona_id) is not None:
            audit_service.record_in(
                conn, user_id=owner_id, action="persona.unshare", target=persona_id
            )


def create_invite(engine: Engine, *, owner_id: str, persona_id: str) -> NewPersonaShareInvite:
    """A new one-time invite. Its token is 256 random bits and only its hash is stored."""
    token = secrets.token_urlsafe(32)
    invite = NewPersonaShareInvite(
        id=f"invite_{uuid.uuid4().hex}", token=token, expires_at=_now() + INVITE_LIFETIME
    )
    with engine.begin() as conn:
        share_id = _lock_own_share(conn, owner_id=owner_id, persona_id=persona_id)
        conn.execute(
            delete(persona_share_invites).where(
                _invites.share_id == share_id, _invites.expires_at <= _now()
            )
        )
        if _count(conn, _invites.share_id, share_id) >= MAX_OPEN_INVITES:
            raise ShareLimitError("too many open invites; cancel one first")
        conn.execute(
            insert(persona_share_invites).values(
                id=invite.id,
                share_id=share_id,
                owner_id=owner_id,
                token_hash=_hash(token),
                expires_at=invite.expires_at,
            )
        )
    return invite


def cancel_invite(engine: Engine, *, owner_id: str, persona_id: str, invite_id: str) -> None:
    """Take an invite back. One already used or cancelled is no error: it cannot be used."""
    with engine.begin() as conn:
        share_id = _lock_own_share(conn, owner_id=owner_id, persona_id=persona_id)
        conn.execute(
            delete(persona_share_invites).where(
                _invites.id == invite_id, _invites.share_id == share_id
            )
        )


def remove_member(engine: Engine, *, owner_id: str, persona_id: str, membership_id: str) -> None:
    """Take the persona away from one member. One already gone is no error."""
    with engine.begin() as conn:
        share_id = _lock_own_share(conn, owner_id=owner_id, persona_id=persona_id)
        this_one = and_(_members.id == membership_id, _members.share_id == share_id)
        if _end_memberships(conn, this_one):
            audit_service.record_in(
                conn,
                user_id=owner_id,
                action="persona.unshare_member",
                target=persona_id,
                metadata={"membership": membership_id},
            )


# --- the invited person ---------------------------------------------------------------------


def look_at_invite(engine: Engine, *, token: str, user_id: str) -> PersonaInvitePreview:
    """What this invite is for. Changes nothing, and tells the owner nothing."""
    token_hash = _hash(token)
    with engine.connect() as conn:
        share_id = _share_for_token(conn, token_hash=token_hash, user_id=user_id)
        share = _share_row(conn, share_id)
        joined = conn.execute(
            select(_members.id).where(_members.share_id == share_id, _members.member_id == user_id)
        ).first()
    if share.owner_id == user_id:
        raise OwnInviteError("this is your own persona; send the link to the person you invite")
    definition = shared_definition_of(share.yaml)
    return PersonaInvitePreview(
        persona_name=definition.name,
        persona_role=definition.role,
        shared_by=share.owner_name,
        already_joined=joined is not None,
    )


def accept_invite(engine: Engine, *, token: str, user_id: str, member_name: str) -> str:
    """Join, and return the id of the member's own copy.

    One transaction, one winner: the share's row is locked, and the invite is deleted by the
    accept that uses it. Accepting again (a lost answer, a double click) returns the same copy.
    Someone who comes back to the same share gets their old copy again, with their memories.
    """
    token_hash = _hash(token)
    with engine.begin() as conn:
        share_id = _share_for_token(conn, token_hash=token_hash, user_id=user_id)
        share = _share_row(conn, share_id, lock=True)
        if share.owner_id == user_id:
            raise OwnInviteError("this is your own persona; send the link to the person you invite")
        if not _answered(conn, user_id):
            raise SensitiveDataAnswerRequiredError(
                "answer the question about sensitive information first"
            )
        joined = conn.execute(
            select(_members.copy_id).where(
                _members.share_id == share_id, _members.member_id == user_id
            )
        ).scalar()
        if joined is not None:
            return str(joined)
        used = conn.execute(
            delete(persona_share_invites)
            .where(
                _invites.token_hash == token_hash,
                _invites.share_id == share_id,
                _invites.expires_at > _now(),
            )
            .returning(_invites.id)
        ).first()
        if used is None:
            raise _invite_invalid()
        if _count(conn, _members.share_id, share_id) >= MAX_MEMBERS:
            raise ShareLimitError("this persona is shared with as many people as it can be")
        copy_id = _open_copy(conn, share_id=share_id, user_id=user_id, source=share.yaml)
        membership_id = f"member_{uuid.uuid4().hex}"
        conn.execute(
            insert(persona_share_members).values(
                id=membership_id,
                share_id=share_id,
                member_id=user_id,
                copy_id=copy_id,
                member_name=member_name,
                invite_hash=token_hash,
            )
        )
        audit_service.record_in(
            conn,
            user_id=user_id,
            action="shared_persona.join",
            target=copy_id,
            metadata={"membership": membership_id},
        )
    return copy_id


def list_shared_with(engine: Engine, *, user_id: str) -> list[SharedPersona]:
    """Every copy this person has, the ended ones too: those still hold what they told it.

    The name and role are the owner's of this moment. The copy's own text is as old as the
    member's last turn, and something the owner has taken out since must not show here. Row
    security hides the owner's row from a member, so this needs the platform engine; of that row
    only the name and the role leave this function.
    """
    source = personas.alias("source")
    joined = and_(_members.copy_id == personas.c.id, _members.member_id == personas.c.owner_id)
    query = (
        select(
            personas.c.id,
            personas.c.shared_from.label("share_id"),
            func.coalesce(source.c.yaml, personas.c.yaml).label("document"),
            _shares.owner_name.label("shared_by"),
            _members.joined_at,
        )
        .select_from(
            personas.outerjoin(persona_share_members, joined)
            .outerjoin(persona_shares, _shares.id == _members.share_id)
            .outerjoin(source, source.c.id == _shares.persona_id)
        )
        .where(personas.c.owner_id == user_id, shared_copy)
        .order_by(personas.c.created_at, personas.c.id)
    )
    with engine.connect() as conn:
        rows = conn.execute(query).mappings().all()
    found = []
    for row in rows:
        name, role = name_and_role(row["document"])
        found.append(
            SharedPersona(
                id=row["id"],
                share_id=row["share_id"],
                active=row["joined_at"] is not None,
                shared_by=row["shared_by"],
                joined_at=row["joined_at"],
                name=name,
                role=role,
            )
        )
    return found


def leave(engine: Engine, *, user_id: str, copy_id: str) -> None:
    """Stop using a shared persona. The copy stays, with only the member's own memories in it."""
    with engine.begin() as conn:
        mine = conn.execute(
            select(personas.c.id).where(
                personas.c.id == copy_id, personas.c.owner_id == user_id, shared_copy
            )
        ).first()
        if mine is None:
            raise SharedPersonaNotFoundError("no shared persona with this id")
        my_own = and_(_members.copy_id == copy_id, _members.member_id == user_id)
        if _end_memberships(conn, my_own):
            audit_service.record_in(
                conn, user_id=user_id, action="shared_persona.leave", target=copy_id
            )


def answered_sensitive_data(engine: Engine, user_id: str) -> bool:
    """Whether this person answered today's question about sensitive information.

    Either answer counts, as in the web app: "Not now" still lets a person talk.
    """
    with engine.connect() as conn:
        return _answered(conn, user_id)


# --- erasure --------------------------------------------------------------------------------


def end_sharing_of(engine: Engine, *, owner_id: str, persona_id: str) -> dict[str, int]:
    """End whatever sharing a persona that is being erased takes part in, either way round.

    As the shared persona: every copy is closed. As a member's copy: the membership goes. One
    transaction and safe to run again, so an erasure that stopped half way repeats it.
    """
    with engine.begin() as conn:
        closed = _close_share(conn, owner_id=owner_id, persona_id=persona_id)
        left = _end_memberships(
            conn, and_(_members.copy_id == persona_id, _members.member_id == owner_id)
        )
    return {"shares": int(closed is not None), "copies": closed or 0, "memberships": left}


# --- helpers --------------------------------------------------------------------------------


def _close_share(conn: Connection, *, owner_id: str, persona_id: str) -> int | None:
    """Close every copy and remove the share. How many copies, or ``None`` if not shared."""
    share_id = conn.execute(
        select(_shares.id)
        .where(_shares.persona_id == persona_id, _shares.owner_id == owner_id)
        .with_for_update()
    ).scalar()
    if share_id is None:
        return None
    closed = _end_memberships(conn, _members.share_id == share_id)
    conn.execute(delete(persona_shares).where(_shares.id == share_id))
    return closed


def _end_memberships(conn: Connection, which: ColumnElement[bool]) -> int:
    """Delete these member rows and empty their copies. Waits for a turn that holds one.

    The name that stays is the owner's of this moment, not the one the copy last took over. The
    owner's row is there to read it from: the foreign keys keep it until no member row is left.
    """
    rows = conn.execute(
        select(_members.id, _members.copy_id, _members.share_id)
        .where(which)
        .order_by(_members.id)
        .with_for_update()
    ).all()
    for row in rows:
        document = conn.execute(
            select(personas.c.yaml)
            .join(persona_shares, _shares.persona_id == personas.c.id)
            .where(_shares.id == row.share_id)
        ).scalar_one()
        conn.execute(delete(persona_share_members).where(_members.id == row.id))
        conn.execute(
            update(personas)
            .where(personas.c.id == row.copy_id, shared_copy)
            .values(yaml=closed_document(document), shared_revision=None)
        )
        conn.execute(
            delete(memory_chunks).where(
                memory_chunks.c.persona_id == row.copy_id,
                memory_chunks.c.kind.in_(AUTHORED_KINDS),
            )
        )
    return len(rows)


def _open_copy(conn: Connection, *, share_id: str, user_id: str, source: str) -> str:
    """The member's copy: the one they had before, or a new one. Not indexed yet."""
    values = {"yaml": shared_definition_of(source).document, "shared_revision": NOT_INDEXED}
    returning = conn.execute(
        update(personas)
        .where(personas.c.owner_id == user_id, personas.c.shared_from == share_id, shared_copy)
        .values(**values)
        .returning(personas.c.id)
    ).scalar()
    if returning is not None:
        return str(returning)
    copy_id = new_persona_id()
    conn.execute(
        insert(personas).values(
            id=copy_id,
            owner_id=user_id,
            schema_version="1.0",
            create_complete=True,
            # Nothing runs for a copy on its own.
            initiative_dial="off",
            shared_from=share_id,
            **values,
        )
    )
    return copy_id


def _share_for_token(conn: Connection, *, token_hash: str, user_id: str) -> str:
    """The share this token opens, or that this person already joined with it.

    One error for a token that is wrong, used, cancelled or expired.
    """
    invite = conn.execute(
        select(_invites.share_id, _invites.token_hash).where(
            _invites.token_hash == token_hash, _invites.expires_at > _now()
        )
    ).first()
    if invite is not None and hmac.compare_digest(invite.token_hash, token_hash):
        return str(invite.share_id)
    joined = conn.execute(
        select(_members.share_id).where(
            _members.member_id == user_id, _members.invite_hash == token_hash
        )
    ).scalar()
    if joined is None:
        raise _invite_invalid()
    return str(joined)


def _share_row(conn: Connection, share_id: str, *, lock: bool = False) -> Row[Any]:
    """The share with its persona's document. Gone meanwhile reads as an invalid invite."""
    query = (
        select(_shares.owner_id, _shares.owner_name, personas.c.yaml)
        .select_from(persona_shares.join(personas, personas.c.id == _shares.persona_id))
        .where(_shares.id == share_id, persona_complete)
    )
    if lock:
        query = query.with_for_update(of=persona_shares)
    row = conn.execute(query).first()
    if row is None:
        raise _invite_invalid()
    return row


def _lock_own_share(conn: Connection, *, owner_id: str, persona_id: str) -> str:
    share_id = conn.execute(
        select(_shares.id)
        .where(_shares.persona_id == persona_id, _shares.owner_id == owner_id)
        .with_for_update()
    ).scalar()
    if share_id is None:
        raise SharedPersonaNotFoundError("this persona is not shared")
    return str(share_id)


def _require_own_persona(conn: Connection, *, owner_id: str, persona_id: str) -> None:
    found = conn.execute(
        select(personas.c.id).where(
            personas.c.id == persona_id, personas.c.owner_id == owner_id, persona_complete
        )
    ).first()
    if found is None:
        raise _persona_not_found(persona_id)


def _answered(conn: Connection, user_id: str) -> bool:
    row = conn.execute(
        select(users.c.sensitive_data_consent, users.c.sensitive_data_consent_version).where(
            users.c.id == user_id
        )
    ).first()
    return (
        row is not None
        and row.sensitive_data_consent is not None
        and row.sensitive_data_consent_version == CURRENT_SENSITIVE_DATA_VERSION
    )


def _count(conn: Connection, column: ColumnElement[str], value: str) -> int:
    return int(conn.execute(select(func.count()).where(column == value)).scalar_one())


def _persona_not_found(persona_id: str) -> PersonaNotFoundError:
    return PersonaNotFoundError("persona not found", context={"id": persona_id})


def _invite_invalid() -> InviteInvalidError:
    return InviteInvalidError("this invite does not work: it was used, canceled or has expired")


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _now() -> datetime:
    return datetime.now(UTC)

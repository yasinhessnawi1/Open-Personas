"""One turn with a shared persona, as the Claude connector asks for it.

The person's own personas go through untouched. For a member's copy, every single call first
proves that the sharing still stands, and takes over the owner's newest definition:

1. The member row is read and held (``FOR SHARE``) until the turn is done. Without it the call is
   refused, however valid the sign-in is. Whoever removes the member waits for that turn, so a
   save is stored whole before the removal, or not at all.
2. The owner's definition, as it is stored now, is compared with the one the copy holds. When it
   differs, the copy is rewritten with the member row held for this call alone (``FOR UPDATE``),
   so no other turn reads a half-written persona. The revision is written last: a crash in
   between leaves the old one, and the next call does the work again.

The copy recalls what this member told this persona, and nothing else: no knowledge graph, no
account name, no summary of the person (:meth:`TurnFactory.build_shared_turn_preparer`).

A person must have answered the app's question about sensitive information before their first
turn, theirs or shared. That is asked on the web page, so here it is only an error that says so.
"""

from __future__ import annotations

from contextlib import contextmanager
from typing import TYPE_CHECKING, Protocol

from persona.errors import PersonaError
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, update

from persona_api.db.models import (
    persona_complete,
    persona_share_members,
    persona_shares,
    personas,
    shared_copy,
)
from persona_api.errors import SensitiveDataAnswerRequiredError, SharingEndedError
from persona_api.services.claude_connector_service import TurnSource
from persona_api.services.shared_definition import SharedDefinition, shared_definition_of
from persona_api.services.shared_persona_service import answered_sensitive_data, list_shared_with

if TYPE_CHECKING:
    from collections.abc import Iterator, Sequence

    from persona.schema.persona import Persona
    from persona.stores.episodic import EpisodicStore
    from persona_runtime.turn_preparer import TurnPreparer
    from sqlalchemy import Engine
    from sqlalchemy.engine import Connection

__all__ = ["ConnectorPersona", "SharedTurns", "TurnFactory"]

#: An owner would have to save between every two steps for a second round to be needed.
_ROUNDS = 5


class TurnFactory(TurnSource, Protocol):
    """What this needs from ``RuntimeFactory``."""

    def build_shared_turn_preparer(self, copy_id: str) -> TurnPreparer: ...

    def shared_episodic_store_for(self, copy_id: str) -> EpisodicStore: ...

    def replace_shared_definition(self, persona: Persona) -> None: ...


class ConnectorPersona(BaseModel):
    """One persona in the connector's list. ``share_id`` is the same for everyone who shares it."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    name: str
    role: str
    share_id: str | None = None


class _CopyTurns:
    """A copy's turn source, for the connector service that asks the same of any persona."""

    def __init__(self, factory: TurnFactory) -> None:
        self._factory = factory

    def build_turn_preparer(self, persona_id: str) -> TurnPreparer:
        return self._factory.build_shared_turn_preparer(persona_id)

    def episodic_store_for(self, persona_id: str) -> EpisodicStore:
        return self._factory.shared_episodic_store_for(persona_id)


class SharedTurns:
    """The connector's door to shared personas. Built only when sharing is switched on."""

    def __init__(self, *, platform: Engine, engine: Engine, factory: TurnFactory) -> None:
        self._platform = platform
        self._engine = engine
        self._factory = factory

    def with_shared(self, user_id: str, own: Sequence[dict[str, str]]) -> list[ConnectorPersona]:
        """The person's own personas, then the ones shared with them that they can use now."""
        with self._engine.connect() as conn:
            rows = conn.execute(select(persona_shares.c.persona_id, persona_shares.c.id)).all()
        shares = {str(persona_id): str(share_id) for persona_id, share_id in rows}
        found = [ConnectorPersona(**p, share_id=shares.get(p["id"])) for p in own]
        for copy in list_shared_with(self._platform, user_id=user_id):
            if copy.active:
                found.append(
                    ConnectorPersona(
                        id=copy.id, name=copy.name, role=copy.role, share_id=copy.share_id
                    )
                )
        return found

    @contextmanager
    def source_for(self, user_id: str, persona_id: str) -> Iterator[TurnSource]:
        """Where this turn's persona comes from. A copy is held until the block ends."""
        if not answered_sensitive_data(self._platform, user_id):
            raise SensitiveDataAnswerRequiredError(
                "answer the question about sensitive information first"
            )
        with self._engine.connect() as conn:  # row level security: the caller's rows only
            is_copy = conn.execute(
                select(personas.c.id).where(personas.c.id == persona_id, shared_copy)
            ).first()
        if is_copy is None:
            yield self._factory
            return
        for _ in range(_ROUNDS):
            with self._platform.begin() as conn:
                newest = _hold(conn, user_id=user_id, copy_id=persona_id, alone=False)
                if newest is None:
                    yield _CopyTurns(self._factory)
                    return
            self._take_over(user_id=user_id, copy_id=persona_id)
        msg = "the shared persona kept changing while a turn began"
        raise PersonaError(msg)

    def _take_over(self, *, user_id: str, copy_id: str) -> None:
        with self._platform.begin() as conn:
            newest = _hold(conn, user_id=user_id, copy_id=copy_id, alone=True)
            if newest is None:
                return  # another call was quicker
            self._factory.replace_shared_definition(
                newest.persona_for(copy_id=copy_id, member_id=user_id)
            )
            conn.execute(
                update(personas)
                .where(personas.c.id == copy_id, shared_copy)
                .values(yaml=newest.document, shared_revision=newest.revision)
            )


def _hold(conn: Connection, *, user_id: str, copy_id: str, alone: bool) -> SharedDefinition | None:
    """Hold the membership; return the owner's definition when the copy does not have it yet.

    Raises:
        SharingEndedError: There is no membership (any more).
    """
    member = conn.execute(
        select(persona_share_members.c.share_id)
        .where(
            persona_share_members.c.copy_id == copy_id,
            persona_share_members.c.member_id == user_id,
        )
        .with_for_update(read=not alone)
    ).first()
    if member is None:
        raise SharingEndedError("this persona is no longer shared with you")
    # The share and its persona cannot go while a member row refers to them.
    source = conn.execute(
        select(personas.c.yaml)
        .select_from(persona_shares.join(personas, personas.c.id == persona_shares.c.persona_id))
        .where(persona_shares.c.id == member.share_id, persona_complete)
    ).scalar_one()
    held = conn.execute(
        select(personas.c.shared_revision).where(personas.c.id == copy_id, shared_copy)
    ).scalar_one()
    newest = shared_definition_of(source)
    return None if newest.revision == held else newest

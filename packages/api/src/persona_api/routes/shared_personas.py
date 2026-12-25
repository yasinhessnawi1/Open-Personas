"""Sharing a persona with named people: the owner's side and the invited person's.

Every route is a 404 unless ``PERSONA_API_SHARED_PERSONAS_ENABLED`` is on in the cloud edition.
The rules and the checks live in :mod:`persona_api.services.shared_persona_service`; it works on
the platform engine, so each call hands it the signed-in user's id and nothing from the request
says whose rows are meant.

An invite's token travels in the request body, never in an address, so it reaches no access log.
"""

from __future__ import annotations

import asyncio
from datetime import datetime  # noqa: TC003 - a runtime Pydantic field type
from typing import TYPE_CHECKING, Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Request, status
from persona.logging import get_logger
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.config import Edition
from persona_api.errors import CloudConfigRefusedError
from persona_api.middleware.rate_limit import rate_limit
from persona_api.routes._params import PersonaIdPath  # noqa: TC001 - read by FastAPI
from persona_api.services import shared_persona_service as service
from persona_api.services.shared_persona_service import (
    NewPersonaShareInvite,
    PersonaInvitePreview,
    PersonaShare,
)
from persona_api.services.user_service import NAME_MAX_LENGTH, normalize_name

if TYPE_CHECKING:
    from sqlalchemy import Engine

    from persona_api.config import APIConfig

__all__ = [
    "INVITE_RATE_LIMIT",
    "INVITE_RATE_LIMIT_KEY",
    "check_shared_personas_config",
    "router",
]

#: Looking at and accepting invites, per person and minute.
INVITE_RATE_LIMIT_KEY = "persona_invite"
INVITE_RATE_LIMIT = 10

_log = get_logger("api.shared_personas")


def check_shared_personas_config(config: APIConfig) -> bool:
    """Whether sharing is on. Refuses to start when it is on without the platform engine."""
    if not config.shared_personas_enabled:
        return False
    if config.edition is not Edition.cloud:
        _log.warning(
            "PERSONA_API_SHARED_PERSONAS_ENABLED is on; shared personas are cloud only: not on"
        )
        return False
    if not config.database_url:
        raise CloudConfigRefusedError(
            "refusing to start: PERSONA_API_SHARED_PERSONAS_ENABLED is on but DATABASE_URL, the "
            "platform role that writes who shares what, is not set.",
            context={"reason": "shared_personas_setting", "setting": "DATABASE_URL"},
        )
    return True


def _platform(request: Request) -> Engine:
    """The engine sharing works on, or a 404 when sharing is off."""
    engine: Engine | None = getattr(request.app.state, "platform_engine", None)
    if not request.app.state.shared_personas or engine is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, detail="shared personas are not enabled")
    return engine


# The switch first: with sharing off, a request is a 404 and is not even counted.
router = APIRouter(prefix="/v1", tags=["shared-personas"], dependencies=[Depends(_platform)])

_invite_limit = Depends(rate_limit(INVITE_RATE_LIMIT_KEY))

_Handle = Annotated[str, Path(pattern=r"^(invite|member)_[0-9a-f]{32}$")]


class _In(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class _Named(_In):
    """A name another person will see. Control characters go; nothing left is refused."""

    name: str = Field(max_length=NAME_MAX_LENGTH)

    @field_validator("name")
    @classmethod
    def _visible(cls, value: str) -> str:
        name = normalize_name(value)
        if name is None:
            msg = "a name is needed"
            raise ValueError(msg)
        return name


class StartSharingRequest(_Named):
    """``name`` is what the people the owner invites see."""


class InviteTokenRequest(_In):
    """The secret part of an invite link."""

    token: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class AcceptInviteRequest(_Named):
    """``name`` is the only thing about this person the owner will see, with the day."""

    token: Annotated[str, StringConstraints(min_length=1, max_length=200)]


class PersonaShareState(BaseModel):
    """Whether a persona is shared, and with whom."""

    model_config = ConfigDict(frozen=True)

    share: PersonaShare | None


class AcceptedInvite(BaseModel):
    """The member's own copy."""

    model_config = ConfigDict(frozen=True)

    persona_id: str


class SharedPersonaOut(BaseModel):
    """A persona somebody shared with this person. An ended one still holds their memories."""

    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    role: str
    active: bool
    shared_by: str | None
    joined_at: datetime | None


# --- the owner ------------------------------------------------------------------------------


@router.get("/personas/{persona_id}/share", response_model=PersonaShareState)
async def get_share(
    persona_id: PersonaIdPath,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaShareState:
    """Whether this persona is shared, who joined and which invites are open."""
    found = await asyncio.to_thread(
        service.share_of, engine, owner_id=user.id, persona_id=persona_id
    )
    return PersonaShareState(share=found)


@router.put("/personas/{persona_id}/share", response_model=PersonaShareState)
async def start_sharing(
    persona_id: PersonaIdPath,
    body: StartSharingRequest,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaShareState:
    """Share this persona, or change the name its owner is shown by."""
    share = await asyncio.to_thread(
        service.start_sharing,
        engine,
        owner_id=user.id,
        persona_id=persona_id,
        owner_name=body.name,
    )
    return PersonaShareState(share=share)


@router.delete("/personas/{persona_id}/share", status_code=status.HTTP_204_NO_CONTENT)
async def stop_sharing(
    persona_id: PersonaIdPath,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    """End the sharing for everyone. Members keep what they told it and lose the persona."""
    await asyncio.to_thread(service.stop_sharing, engine, owner_id=user.id, persona_id=persona_id)


@router.post(
    "/personas/{persona_id}/share/invites",
    response_model=NewPersonaShareInvite,
    status_code=status.HTTP_201_CREATED,
)
async def create_invite(
    persona_id: PersonaIdPath,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> NewPersonaShareInvite:
    """A new invite for one person. The answer holds its token, which is not shown again."""
    return await asyncio.to_thread(
        service.create_invite, engine, owner_id=user.id, persona_id=persona_id
    )


@router.delete(
    "/personas/{persona_id}/share/invites/{invite_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def cancel_invite(
    persona_id: PersonaIdPath,
    invite_id: _Handle,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    """Take an open invite back."""
    await asyncio.to_thread(
        service.cancel_invite,
        engine,
        owner_id=user.id,
        persona_id=persona_id,
        invite_id=invite_id,
    )


@router.delete(
    "/personas/{persona_id}/share/members/{membership_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_member(
    persona_id: PersonaIdPath,
    membership_id: _Handle,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    """Take the persona away from one member, at once."""
    await asyncio.to_thread(
        service.remove_member,
        engine,
        owner_id=user.id,
        persona_id=persona_id,
        membership_id=membership_id,
    )


# --- the invited person ---------------------------------------------------------------------


@router.post(
    "/persona-invites/look", response_model=PersonaInvitePreview, dependencies=[_invite_limit]
)
async def look_at_invite(
    body: InviteTokenRequest,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> PersonaInvitePreview:
    """What an invite is for, before saying yes. Changes nothing and tells the owner nothing."""
    return await asyncio.to_thread(
        service.look_at_invite, engine, token=body.token, user_id=user.id
    )


@router.post("/persona-invites/accept", response_model=AcceptedInvite, dependencies=[_invite_limit])
async def accept_invite(
    body: AcceptInviteRequest,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> AcceptedInvite:
    """Join. Safe to send again: the same person gets the same copy."""
    copy_id = await asyncio.to_thread(
        service.accept_invite,
        engine,
        token=body.token,
        user_id=user.id,
        member_name=body.name,
    )
    return AcceptedInvite(persona_id=copy_id)


@router.get("/shared-personas", response_model=list[SharedPersonaOut])
async def list_shared_personas(
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> list[SharedPersonaOut]:
    """The personas others shared with this person, also those whose sharing has ended."""
    found = await asyncio.to_thread(service.list_shared_with, engine, user_id=user.id)
    return [SharedPersonaOut(**p.model_dump(exclude={"share_id"})) for p in found]


@router.delete("/shared-personas/{persona_id}/membership", status_code=status.HTTP_204_NO_CONTENT)
async def leave(
    persona_id: PersonaIdPath,
    engine: Engine = Depends(_platform),
    user: AuthenticatedUser = Depends(get_current_user),
) -> None:
    """Leave a shared persona. What this person told it stays theirs until they delete it.

    Deleting the copy with everything in it is ``DELETE /v1/personas/{persona_id}``, as for any
    persona.
    """
    await asyncio.to_thread(service.leave, engine, user_id=user.id, copy_id=persona_id)

"""Open Persona as an MCP server, so a page on claude.ai can use a persona.

Three tools over streamable HTTP at ``/mcp``, behind the person's own sign-in. Off unless
``PERSONA_API_MCP_SERVER_ENABLED`` is on in the cloud edition; the routes are not there
otherwise, so both addresses answer 404.

**Sign-in.** Clerk is the authorization server. A request without a valid access token gets a
401 that names the metadata address, which names Clerk, which is how Claude finds the sign-in.
The verifier takes only an access token issued for exactly this address. The normal API refuses
such a token, and this address refuses a normal session token (``persona.auth.jwt_verifier``).

**Whose data.** The MCP library runs a tool in a task of its own, not in the request's, so a
value bound around the request would not reach it. The user id travels on the request's scope
instead. The tool binds it to ``current_user_id`` inside the worker thread that does the work,
whose context is a copy, so two calls at once cannot see each other's user.

**Shared personas.** With sharing on, a persona somebody shared with this person is in the list as
their own copy, and each turn goes through :class:`~persona_api.services.shared_turns.SharedTurns`
first, which checks that the sharing still stands.

**Errors.** A tool answers with a plain sentence. Another person's persona and one that does not
exist read the same. Persona text, messages, facts and tokens are never logged.
"""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, nullcontext
from importlib.metadata import version
from typing import TYPE_CHECKING, Annotated, Any, Literal, TypeVar
from urllib.parse import urlsplit

import httpx
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from persona.auth import make_jwks_verifier
from persona.errors import (
    MemoryOwnerMissingError,
    PersonaNotFoundError,
    SigningKeysUnavailableError,
)
from persona.logging import get_logger
from pydantic import BaseModel, Field, SerializerFunctionWrapHandler, model_serializer
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from persona_api.config import Edition
from persona_api.editions.owner_resolver import CloudOwnerResolver
from persona_api.errors import (
    AuthenticationError,
    CloudConfigRefusedError,
    RateLimitExceededError,
    SensitiveDataAnswerRequiredError,
    SharingEndedError,
)
from persona_api.middleware.rls_context import current_user_id
from persona_api.services import claude_connector_service as service
from persona_api.services.prepared_memory_watch import PreparedMemoryWatch
from persona_api.services.shared_turns import SharedTurns

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Awaitable, Callable
    from contextlib import AbstractContextManager

    from fastapi import FastAPI
    from persona.auth import AuthenticatedUser
    from persona_runtime.turn_preparer import PreparedTurn
    from sqlalchemy import Engine
    from starlette.types import Message, Receive, Scope, Send

    from persona_api.config import APIConfig
    from persona_api.middleware.rate_limit import RateLimiter
    from persona_api.services.shared_turns import TurnFactory

__all__ = [
    "MCP_PATH",
    "METADATA_PATH",
    "SAVE_RATE_LIMIT_KEY",
    "check_mcp_server_config",
    "mount_mcp_server",
    "serve_mcp",
]

MCP_PATH = "/mcp"
METADATA_PATH = f"/.well-known/oauth-protected-resource{MCP_PATH}"

#: The rate limit bucket of every request here, at the default limit, and of a saved turn.
RATE_LIMIT_KEY = "mcp"
SAVE_RATE_LIMIT_KEY = "mcp_save_turn"

#: Origins a browser may send besides our own. Claude's servers send none.
_CLAUDE_ORIGINS = ("https://claude.ai", "https://claude.com")

_MAX_BODY_BYTES = 1024 * 1024
_MAX_EARLIER_TURNS = 40
_MAX_TEXT = 16_000
_MAX_FACT = 500
_JWKS_TIMEOUT_S = 5.0
_USER_KEY = "persona_api.mcp_user_id"

_log = get_logger("api.mcp_server")

_T = TypeVar("_T")


# --- configuration --------------------------------------------------------------------------


def check_mcp_server_config(config: APIConfig) -> bool:
    """Whether to serve MCP. Refuses to start when it is on and a needed setting is wrong."""
    if not config.mcp_server_enabled:
        return False
    if config.edition is not Edition.cloud:
        _log.warning("PERSONA_API_MCP_SERVER_ENABLED is on; the MCP server is cloud only: not on")
        return False
    settings = {
        "PERSONA_API_MCP_SERVER_URL": config.mcp_server_url,
        "PERSONA_API_MCP_SERVER_ISSUER": config.mcp_server_issuer,
        "PERSONA_API_MCP_SERVER_JWKS_URL": config.mcp_server_jwks_url,
    }
    for name, value in settings.items():
        parts = urlsplit(value)
        if parts.scheme != "https" or not parts.netloc or parts.query or parts.fragment:
            raise CloudConfigRefusedError(
                f"refusing to start: PERSONA_API_MCP_SERVER_ENABLED is on but {name} is not an "
                "https address.",
                context={"reason": "mcp_server_setting", "setting": name},
            )
    if urlsplit(config.mcp_server_url).path != MCP_PATH:
        raise CloudConfigRefusedError(
            f"refusing to start: PERSONA_API_MCP_SERVER_URL must end in {MCP_PATH}, the path "
            "this server answers on.",
            context={"reason": "mcp_server_setting", "setting": "PERSONA_API_MCP_SERVER_URL"},
        )
    return True


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


# --- the tools ------------------------------------------------------------------------------

_Id = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_.:-]+$")]
_Text = Annotated[str, Field(min_length=1, max_length=_MAX_TEXT)]


class PersonaInfo(BaseModel):
    """One persona."""

    id: str
    name: str
    role: str
    share_id: str | None = Field(
        default=None,
        description="Only there for a shared persona: the same for its owner and everyone it is "
        "shared with, while id is each person's own.",
    )

    @model_serializer(mode="wrap")
    def _without_an_empty_share_id(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """Left out instead of null: pages made before sharing read this list."""
        return {k: v for k, v in handler(self).items() if k != "share_id" or v is not None}


class PersonaList(BaseModel):
    """The personas this person can use."""

    personas: list[PersonaInfo]


class EarlierTurn(BaseModel):
    """One earlier message of this chat."""

    role: Literal["user", "assistant"]
    content: Annotated[str, Field(max_length=_MAX_TEXT)]


class PreparedTurnResult(BaseModel):
    """What to answer with. Exactly one of ``instructions`` and ``fixed_reply`` is set."""

    crisis: bool
    instructions: str | None
    fixed_reply: str | None
    memory: Literal["found", "none", "unavailable"] | None = Field(
        default=None,
        description="Whether instructions hold something the persona remembers. found: at least "
        "one earlier conversation or piece of knowledge. none: nothing was found for this "
        "message. unavailable: its memory could not be read or did not fit, so there may be "
        "more. null when crisis is true.",
    )


class SavedTurnResult(BaseModel):
    """Whether this call stored the turn."""

    status: Literal["saved", "already_saved"]


def _user_of(ctx: Context[Any, Any]) -> str:
    """The signed-in user of the request this call came in on. A missing one is an error."""
    request = ctx.request_context.request
    if not isinstance(request, Request):
        msg = "a tool was called outside an HTTP request"
        raise RuntimeError(msg)
    return str(request.scope[_USER_KEY])


async def _as_user(user_id: str, work: Callable[[], _T]) -> _T:
    """Run ``work`` in a thread as ``user_id``, and turn what goes wrong into a plain answer."""

    def bound() -> _T:
        token = current_user_id.set(user_id)
        try:
            return work()
        finally:
            current_user_id.reset(token)

    try:
        return await asyncio.to_thread(bound)
    except (PersonaNotFoundError, MemoryOwnerMissingError):
        raise ToolError("No persona with this id. Call list_personas for the ids.") from None
    except SharingEndedError:
        raise ToolError(
            "This persona is no longer shared with you. What you told it is still yours: open "
            "the Open Personas web app, Personas, Shared with you, to read or delete it."
        ) from None
    except SensitiveDataAnswerRequiredError:
        raise ToolError(
            "Before your first conversation, open the Open Personas web app, sign in and answer "
            "the question about sensitive information. Then try again here."
        ) from None
    except service.EmptyTextError:
        raise ToolError("The message, the reply and every fact must contain text.") from None
    except RateLimitExceededError as exc:
        wait = exc.context.get("retry_after", "60")
        raise ToolError(f"Too many requests. Try again in {wait} seconds.") from None
    except Exception as exc:  # noqa: BLE001 - the caller must not read an internal error
        # The type only: a database error quotes the statement's values, which are the user's.
        _log.error("mcp tool failed error={kind}", kind=type(exc).__name__)
        raise ToolError("Something went wrong on our side. Try again.") from None


def _build_server(
    *,
    engine: Engine,
    factory: service.TurnSource,
    limiter: RateLimiter,
    shared: SharedTurns | None = None,
) -> MCPServer:
    def source_for(user_id: str, persona_id: str) -> AbstractContextManager[service.TurnSource]:
        if shared is None:
            return nullcontext(factory)
        return shared.source_for(user_id, persona_id)

    watch = PreparedMemoryWatch()
    server = MCPServer(
        "Open Personas",
        version=version("persona-api"),
        instructions=(
            "Talk as one of the user's personas. Call prepare_turn before each answer and "
            "save_turn after it."
        ),
        # Building an MCPServer sets up the root logger. WARNING is the level it has anyway; INFO
        # would print every library's requests, addresses included.
        log_level="WARNING",
        # Nothing here changes while a client listens, and each listener would hold a connection
        # open that the rate limit counts as one request.
        subscriptions=False,
    )
    reads = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    @server.tool(title="List personas", annotations=reads)
    async def list_personas(ctx: Context[Any, Any]) -> PersonaList:
        """List the personas this user can talk to, with id, name and role."""
        user_id = _user_of(ctx)

        def find() -> list[PersonaInfo]:
            own = service.list_personas(engine)
            if shared is None:
                return [PersonaInfo(**p) for p in own]
            return [PersonaInfo(**p.model_dump()) for p in shared.with_shared(user_id, own)]

        return PersonaList(personas=await _as_user(user_id, find))

    @server.tool(title="Prepare a turn", annotations=reads)
    async def prepare_turn(
        ctx: Context[Any, Any],
        persona_id: Annotated[_Id, Field(description="An id from list_personas.")],
        message: Annotated[_Text, Field(description="The user's new message.")],
        earlier_turns: Annotated[
            list[EarlierTurn],
            Field(
                max_length=_MAX_EARLIER_TURNS,
                description="This chat so far, oldest first, without the new message.",
            ),
        ] = [],  # noqa: B006 - read only, and the schema shows it as the default
    ) -> PreparedTurnResult:
        """Get the instructions for answering one message as the persona, with what it remembers.

        Use instructions as the system prompt, then answer the message. If crisis is true, show
        fixed_reply exactly as it is and do not write an answer. memory says whether the
        instructions hold something the persona remembers: found, none or unavailable.
        """
        earlier = [(t.role, t.content) for t in earlier_turns]
        user_id = _user_of(ctx)

        def prepare() -> PreparedTurn:
            with source_for(user_id, persona_id) as source:
                return service.prepare_turn(
                    source,
                    persona_id=persona_id,
                    message=message,
                    earlier=earlier,
                    watch=watch,
                )

        turn = await _as_user(user_id, prepare)
        return PreparedTurnResult(
            crisis=turn.fixed_reply is not None,
            instructions=turn.instructions,
            fixed_reply=turn.fixed_reply,
            memory=turn.memory,
        )

    @server.tool(
        title="Save a turn",
        annotations=ToolAnnotations(
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def save_turn(
        ctx: Context[Any, Any],
        persona_id: Annotated[_Id, Field(description="An id from list_personas.")],
        conversation_id: Annotated[_Id, Field(description="Your id for this chat.")],
        turn_id: Annotated[
            _Id, Field(description="Your unique id for this turn. Send the same id on a retry.")
        ],
        message: Annotated[_Text, Field(description="What the user wrote.")],
        reply: Annotated[_Text, Field(description="What the persona answered.")],
        facts: Annotated[
            list[Annotated[str, Field(min_length=1, max_length=_MAX_FACT)]],
            Field(
                max_length=service.MAX_FACTS,
                description="Facts worth remembering from this turn, one short sentence each.",
            ),
        ] = [],  # noqa: B006 - read only, and the schema shows it as the default
    ) -> SavedTurnResult:
        """Save one finished turn to the persona's memory.

        A turn id is stored once. Saving it again changes nothing and returns already_saved,
        also when the user has deleted the turn since. If this call fails, the turn may not be
        saved: tell the user, or call again with the same turn_id.
        """
        user_id = _user_of(ctx)

        def save() -> bool:
            limiter.check(user_id, SAVE_RATE_LIMIT_KEY)
            with source_for(user_id, persona_id) as source:
                return service.save_turn(
                    source,
                    engine=engine,
                    owner_id=user_id,
                    persona_id=persona_id,
                    conversation_id=conversation_id,
                    turn_id=turn_id,
                    message=message,
                    reply=reply,
                    facts=facts,
                )

        return SavedTurnResult(status="saved" if await _as_user(user_id, save) else "already_saved")

    return server


# --- HTTP -----------------------------------------------------------------------------------


class _McpEndpoint:
    """The ASGI app at ``/mcp``: sign-in and limits first, then the MCP library."""

    def __init__(self, config: APIConfig) -> None:
        self._challenge = (
            f'Bearer resource_metadata="{_origin(config.mcp_server_url)}{METADATA_PATH}"'
        )
        self._owners = CloudOwnerResolver()
        #: Set while the app runs (:func:`serve_mcp`).
        self.verify: Callable[[str], Awaitable[AuthenticatedUser]] | None = None
        self.server: MCPServer | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        server, verify = self.server, self.verify
        if server is None or verify is None:
            await JSONResponse({"error": "unavailable"}, status_code=503)(scope, receive, send)
            return
        answer = await self._refuse(request, verify) or await self._read_body(request)
        if isinstance(answer, Response):
            await answer(scope, receive, send)
            return
        body = answer
        sent = False

        async def replay() -> Message:
            nonlocal sent
            if sent:
                return await receive()
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}

        await server.session_manager.handle_request(scope, replay, send)

    async def _refuse(
        self, request: Request, verify: Callable[[str], Awaitable[AuthenticatedUser]]
    ) -> Response | None:
        """The answer that ends the request here, or ``None`` with the user on the scope."""
        try:
            user = await self._owners.resolve(request, verify)
        except SigningKeysUnavailableError:
            # Nothing is wrong with the token, so a 401 would send the person to sign in again.
            return JSONResponse(
                {"error": "unavailable", "detail": "sign-in cannot be checked now, try again"},
                status_code=503,
                headers={"Retry-After": "10"},
            )
        except AuthenticationError:
            challenge = self._challenge
            if request.headers.get("Authorization"):
                challenge += ', error="invalid_token"'
            return JSONResponse(
                {"error": "authentication_error", "detail": "sign in to use this server"},
                status_code=401,
                headers={"WWW-Authenticate": challenge},
            )
        # AccountErasedError and RateLimitExceededError go to the API's own handlers: 410, 429.
        request.app.state.rate_limiter.check(user.id, RATE_LIMIT_KEY)
        if request.method != "POST":
            # No session to stream from (GET) or to end (DELETE).
            return JSONResponse(
                {"error": "method_not_allowed"}, status_code=405, headers={"Allow": "POST"}
            )
        request.scope[_USER_KEY] = user.id
        return None

    @staticmethod
    async def _read_body(request: Request) -> bytes | Response:
        body = bytearray()
        async for part in request.stream():
            body += part
            if len(body) > _MAX_BODY_BYTES:
                return JSONResponse({"error": "request_too_large"}, status_code=413)
        return bytes(body)


def mount_mcp_server(app: FastAPI, config: APIConfig) -> None:
    """Add the two routes when the setting is on. Off, both addresses stay a 404."""
    app.state.mcp_endpoint = None
    if not check_mcp_server_config(config):
        return
    endpoint = _McpEndpoint(config)
    app.state.mcp_endpoint = endpoint
    metadata = {
        # Claude compares this with the address the user typed, character by character.
        "resource": config.mcp_server_url,
        "authorization_servers": [config.mcp_server_issuer],
        "scopes_supported": ["profile", "email"],
        "bearer_methods_supported": ["header"],
        "resource_name": "Open Personas",
    }

    async def protected_resource(_: Request) -> JSONResponse:
        return JSONResponse(metadata, headers={"Cache-Control": "public, max-age=3600"})

    app.router.routes.append(Route(MCP_PATH, endpoint=endpoint))
    app.router.routes.append(Route(METADATA_PATH, endpoint=protected_resource, methods=["GET"]))


@asynccontextmanager
async def serve_mcp(app: FastAPI, factory: TurnFactory | None) -> AsyncIterator[None]:
    """Run the MCP server while the app runs. Nothing happens when it is off."""
    endpoint: _McpEndpoint | None = app.state.mcp_endpoint
    if endpoint is None:
        yield
        return
    config: APIConfig = app.state.config
    engine = app.state.rls_engine
    if engine is None or factory is None:
        raise CloudConfigRefusedError(
            "refusing to start: PERSONA_API_MCP_SERVER_ENABLED is on but the database or the "
            "model tiers are not configured.",
            context={"reason": "mcp_server_no_runtime"},
        )
    # One session manager runs once, so a new server for each start of the app.
    shared = (
        SharedTurns(platform=app.state.platform_engine, engine=engine, factory=factory)
        if getattr(app.state, "shared_personas", False)
        else None
    )
    server = _build_server(
        engine=engine, factory=factory, limiter=app.state.rate_limiter, shared=shared
    )
    # Builds the session manager; its routes are not used.
    server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(
            allowed_hosts=[urlsplit(config.mcp_server_url).netloc],
            allowed_origins=[_origin(config.mcp_server_url), *_CLAUDE_ORIGINS],
        ),
    )
    async with httpx.AsyncClient(timeout=_JWKS_TIMEOUT_S) as http:

        async def fetch_jwks() -> dict[str, Any]:
            response = await http.get(config.mcp_server_jwks_url)
            response.raise_for_status()
            keys: dict[str, Any] = response.json()
            return keys

        endpoint.verify = make_jwks_verifier(
            jwks_url=config.mcp_server_jwks_url,
            audience=config.mcp_server_url,
            algorithms=["RS256"],
            fetch_jwks=fetch_jwks,
            access_token_issuer=config.mcp_server_issuer,
        )
        async with server.session_manager.run():
            endpoint.server = server
            _log.info("MCP server on at {url}", url=config.mcp_server_url)
            try:
                yield
            finally:
                endpoint.server = None
                endpoint.verify = None

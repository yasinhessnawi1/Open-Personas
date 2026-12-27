"""A persona's files and their versions over HTTP (Spec FV0 T13, D-FV0-23).

Every route is owner-scoped and runs the persona-visibility pre-flight first, so another
owner's persona answers 404 exactly as a persona that does not exist, before any file is
looked at. Edits and rollbacks are the user's own (``source='user'``), through the one
:class:`~persona_api.services.file_edit_service.FileEditService` the persona's tool uses
too; the service records the ``file.edit`` audit row.

- ``GET .../files/resolve?ref=``: the file and version a workspace ref names, with D-FV0-23's
  rule when a path is shared (the request's conversation's file, else the most recent);
  a ref no file names registers lazily (D-FV0-02).
- ``GET .../files/{file_id}``: the file and its head.
- ``GET .../files/{file_id}/versions``: the versions, oldest first, a page at a time and
  without their operations (each can be hundreds of KiB); a file's head has its own.
- ``GET .../files/{file_id}/versions/{n}/content``: version ``n``'s bytes, served by the
  same function and header rules as the uploads serve route (``nosniff``, attachment for
  office types after their structure check, the immutable cache for ``files/`` refs).
- ``POST .../files/{file_id}/edits``: the kind's ``FileEdit``; its ``base_version`` must be
  the head, else 409 with the head.
- ``POST .../files/{file_id}/rollback``: a new head with version K's bytes.

The contract's refusals answer with their sentence and reason: stale 409, consent 403,
too large 413, unsupported and would-damage 422; a busy or limited worker 503 or 429 with
``Retry-After``, as the upload does. An edit body is bounded before it is parsed
(:data:`MAX_EDIT_BODY_BYTES`).
"""

from __future__ import annotations

import asyncio
import json
import re
import uuid
from functools import partial
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import Response
from fastapi.routing import APIRoute
from persona.documents.errors import CorruptDocumentError, DocumentTooLongError
from persona.errors import PersonaError, PersonaNotFoundError
from persona.files.errors import (
    FileEditConsentRequiredError,
    FileEditWouldDamageError,
    FileTooLargeError,
    StaleFileVersionError,
    UnsupportedFileOperationError,
)
from persona.files.limits import MAX_OPERATIONS
from persona.files.model import EditResult, FileRef, FileVersion, ResolvedRef
from persona.files.operations import FileEdit, Rollback  # noqa: TC002 - FastAPI reads them
from pydantic import BaseModel, ConfigDict

from persona_api.auth import AuthenticatedUser, get_current_user
from persona_api.document_worker.admission import (
    DocumentParseBudgetError,
    DocumentParseCooldownError,
)
from persona_api.document_worker.pool import (
    DocumentParserBusyError,
    DocumentParserUnavailableError,
)
from persona_api.middleware.rate_limit import rate_limit
from persona_api.routes._params import PersonaIdPath
from persona_api.routes.uploads import (
    authenticate_before_body,
    rate_limit_before_body,
    serve_workspace_file,
)
from persona_api.services import persona_service
from persona_api.services.file_edit_service import (
    FileActor,
    FileEditService,
    file_edit_service_for,
)
from persona_api.services.file_version_store import PostgresFileVersionStore

if TYPE_CHECKING:
    from collections.abc import Callable

__all__ = [
    "MAX_EDIT_BODY_BYTES",
    "MAX_EDIT_JSON_VALUES",
    "FileDetail",
    "FileVersions",
    "router",
]

#: The largest edit or rollback body the routes read (Review B, B-M3: 16 MiB at T13). The
#: contract bounds an edit's operations (200) and cell writes (2,000), not its bytes; 8 MiB
#: holds a whole rewrite of a 5 MiB text file (the text edit cap) with its JSON escaping,
#: and keeps the parse of the largest body a few times its size, never hundreds of MiB.
MAX_EDIT_BODY_BYTES: int = 8 * 1024 * 1024


class FileDetail(BaseModel):
    """A file and its head version."""

    model_config = ConfigDict(frozen=True)

    file: FileRef
    head: FileVersion


#: The most versions one answer of the version list holds.
MAX_LISTED_VERSIONS: int = 200


class FileVersions(BaseModel):
    """A page of a file's versions, oldest first, each without its operations. There are
    more when the last one is older than ``file.head_version``: ask again ``after`` it."""

    model_config = ConfigDict(frozen=True)

    file: FileRef
    versions: tuple[FileVersion, ...]


def _edit_too_large(received: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail={
            "error": "edit_too_large",
            "detail": (
                f"This edit is too large to send: the limit is "
                f"{MAX_EDIT_BODY_BYTES // (1024 * 1024)} MB."
            ),
            "context": {"max_bytes": str(MAX_EDIT_BODY_BYTES), "received_bytes": str(received)},
        },
    )


#: The most JSON values (strings, numbers, literals, objects, arrays) an edit body may hold,
#: counted before it is parsed (Review B, B-M3). The bytes alone do not bound the parse: a
#: 16 MiB body of ``[{},{},...]`` is 5.6 million objects. A real edit holds at most 200
#: operations and 2,000 cell writes; a whole-file rewrite of a 5 MiB text file as lines is
#: about 100,000 values at 50 characters a line.
MAX_EDIT_JSON_VALUES: int = 250_000

#: One JSON value's start, strings consumed whole (possessive, so no backtracking), so
#: brackets and digits inside a string are never counted.
_JSON_VALUE = re.compile(rb'"(?:[^"\\]++|\\.)*+"|[\[{]|-?[0-9]++|true|false|null')


def _too_many_values(count: int) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_413_CONTENT_TOO_LARGE,
        detail={
            "error": "edit_too_large",
            "detail": "This edit holds too many values to send in one request.",
            "context": {"max_values": str(MAX_EDIT_JSON_VALUES), "values": str(count)},
        },
    )


def _count_values(body: bytes) -> int:
    """JSON values in ``body``, counting to one past the limit at most."""
    count = 0
    for _ in _JSON_VALUE.finditer(body):
        count += 1
        if count > MAX_EDIT_JSON_VALUES:
            break
    return count


#: The most keys any object in an edit or rollback body may have (Review B second pass,
#: C-1). The contract's widest object has six fields and no free-form object (a JSON edit's
#: value is JSON text); each key past the model's fields is one validation error.
MAX_EDIT_OBJECT_KEYS: int = 16

#: The most validation errors an edit or rollback answer lists; the rest are counted.
MAX_LISTED_ERRORS: int = 10


def _shape_errors(parsed: object) -> list[dict[str, Any]]:
    """What the body's shape already refuses, before any model validates it: more
    operations than the contract allows, or an object with more keys than any of its
    models has. Each would otherwise cost one validation error per element."""
    if isinstance(parsed, dict):
        operations = parsed.get("operations")
        if isinstance(operations, list) and len(operations) > MAX_OPERATIONS:
            return [
                {
                    "type": "too_long",
                    "loc": ("body", "operations"),
                    "msg": f"One edit holds at most {MAX_OPERATIONS} operations.",
                    "ctx": {"max_length": MAX_OPERATIONS, "actual_length": len(operations)},
                }
            ]
    # Only the containers are walked, and no location is kept for each: an object with
    # too many keys is reported against the body.
    stack: list[object] = [parsed]
    while stack:
        value = stack.pop()
        if isinstance(value, dict):
            if len(value) > MAX_EDIT_OBJECT_KEYS:
                return [
                    {
                        "type": "too_many_keys",
                        "loc": ("body",),
                        "msg": f"An object in this edit has at most {MAX_EDIT_OBJECT_KEYS} keys.",
                        "ctx": {"max_keys": MAX_EDIT_OBJECT_KEYS, "keys": len(value)},
                    }
                ]
            stack.extend(each for each in value.values() if isinstance(each, dict | list))
        elif isinstance(value, list):
            stack.extend(each for each in value if isinstance(each, dict | list))
    return []


def _parsed(body: bytes) -> tuple[object, list[dict[str, Any]]] | None:
    """The body parsed once, with what its shape refuses; ``None`` when it does not parse
    (FastAPI then answers its own ``json_invalid``)."""
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):
        return None
    return parsed, _shape_errors(parsed)


def _listed(errors: list[Any]) -> list[dict[str, Any]]:
    """At most :data:`MAX_LISTED_ERRORS` errors, never with their input, then a count of
    the rest (Review B second pass, C-1)."""
    listed: list[dict[str, Any]] = [
        {k: v for k, v in e.items() if k not in ("input", "url")}
        for e in errors[:MAX_LISTED_ERRORS]
    ]
    if len(errors) > MAX_LISTED_ERRORS:
        rest = len(errors) - MAX_LISTED_ERRORS
        listed.append(
            {
                "type": "more_errors",
                "loc": ("body",),
                "msg": f"{rest} more errors are not listed.",
                "ctx": {"errors": len(errors)},
            }
        )
    return listed


class _BoundedBodyRoute(APIRoute):
    """An edit or rollback body is read only after the caller is known and counted
    (Review B, B-M3, the uploads route's F7): authentication and the rate limit run first,
    then a declared ``Content-Length`` over :data:`MAX_EDIT_BODY_BYTES` is refused, the
    bytes actually received are counted however the body arrives, and the JSON values in
    it are counted (:data:`MAX_EDIT_JSON_VALUES`) before anything parses it."""

    def get_route_handler(self) -> Any:  # noqa: ANN401 (Starlette's handler type)
        original = super().get_route_handler()

        async def bounded(request: Request) -> Any:  # noqa: ANN401
            if request.method != "POST":
                return await original(request)
            user = await authenticate_before_body(request)
            rate_limit_before_body(request, user)
            declared = request.headers.get("content-length")
            if declared is not None and declared.isdigit() and int(declared) > MAX_EDIT_BODY_BYTES:
                raise _edit_too_large(int(declared))
            received = 0
            receive = request.receive

            async def counted() -> Any:  # noqa: ANN401 (an ASGI message)
                nonlocal received
                message = await receive()
                if message.get("type") == "http.request":
                    received += len(message.get("body", b""))
                    if received > MAX_EDIT_BODY_BYTES:
                        raise _edit_too_large(received)
                return message

            body = await Request(request.scope, counted).body()
            values = await asyncio.to_thread(_count_values, body)
            if values > MAX_EDIT_JSON_VALUES:
                raise _too_many_values(values)
            # Review B second pass, C-1: parsed once, here, and its shape checked before
            # any model validates it, so a small body cannot raise one validation error
            # per element (each list the contract validates also stops at its first bad
            # item, ``fail_fast``).
            parsed = await asyncio.to_thread(_parsed, body)
            if parsed is not None and parsed[1]:
                raise RequestValidationError(parsed[1])
            replayed = False

            async def replay() -> Any:  # noqa: ANN401 (an ASGI message)
                nonlocal replayed
                if replayed:
                    return await receive()
                replayed = True
                return {"type": "http.request", "body": body, "more_body": False}

            replaying = Request(request.scope, replay)
            if parsed is not None:
                # FastAPI reads the JSON through ``Request.json``, which keeps what it
                # parsed in ``_json``: the body is not parsed a second time.
                replaying._json = parsed[0]  # noqa: SLF001
            try:
                return await original(replaying)
            except RequestValidationError as exc:
                # The contract's own refusal of the body, without echoing the body back
                # (an 8 MiB value repeated in the error would cost several times its
                # size), and at most a few errors (C-1).
                raise RequestValidationError(_listed(list(exc.errors()))) from None

        return bounded


router = APIRouter(prefix="/v1/personas", tags=["files"], route_class=_BoundedBodyRoute)


def _ensure_persona_visible(request: Request, persona_id: str) -> None:
    """The pre-flight: another owner's persona is not found, before any file is read."""
    persona_service.get_persona(rls_engine=request.app.state.rls_engine, persona_id=persona_id)


def _service(request: Request) -> FileEditService:
    service = file_edit_service_for(request.app.state)
    if service is None:  # pragma: no cover - a served app always has an engine
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"error": "files_unavailable", "detail": "files are not available here"},
        )
    return service


def _file_id(file_id: str) -> str:
    """A path's file id must be one: anything else names no file (never a ref here)."""
    try:
        if str(uuid.UUID(file_id)) == file_id:
            return file_id
    except ValueError:
        pass
    raise PersonaNotFoundError("That file was not found.", context={"file_id": file_id[:64]})


def _refusal(code: int, error: str, exc: PersonaError, **headers: str) -> HTTPException:
    return HTTPException(
        status_code=code,
        detail={"error": error, "detail": exc.message, "context": dict(exc.context)},
        headers=headers or None,
    )


async def _run(work: Callable[[], Any]) -> Any:  # noqa: ANN401
    """Run a service call, answering the contract's refusals with their status, sentence
    and reason. Not-found passes through to the standard 404."""
    try:
        return await work()
    except StaleFileVersionError as exc:
        raise _refusal(status.HTTP_409_CONFLICT, "stale_file_version", exc) from exc
    except FileEditConsentRequiredError as exc:
        raise _refusal(status.HTTP_403_FORBIDDEN, "file_edit_consent_required", exc) from exc
    except FileTooLargeError as exc:
        raise _refusal(status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large", exc) from exc
    except UnsupportedFileOperationError as exc:
        raise _refusal(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "unsupported_file_operation", exc
        ) from exc
    except FileEditWouldDamageError as exc:
        raise _refusal(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "file_edit_would_damage", exc
        ) from exc
    except CorruptDocumentError as exc:
        raise _refusal(status.HTTP_422_UNPROCESSABLE_CONTENT, "corrupt_document", exc) from exc
    except DocumentTooLongError as exc:
        raise _refusal(status.HTTP_422_UNPROCESSABLE_CONTENT, "document_too_long", exc) from exc
    except (DocumentParseBudgetError, DocumentParseCooldownError) as exc:
        retry = exc.context.get("retry_after_seconds", "60")
        raise _refusal(
            status.HTTP_429_TOO_MANY_REQUESTS,
            exc.context.get("reason", "parse_budget_exhausted"),
            exc,
            **{"Retry-After": retry},
        ) from exc
    except DocumentParserBusyError as exc:
        retry = exc.context.get("retry_after_seconds", "10")
        raise _refusal(
            status.HTTP_503_SERVICE_UNAVAILABLE, "parser_busy", exc, **{"Retry-After": retry}
        ) from exc
    except DocumentParserUnavailableError as exc:
        raise _refusal(status.HTTP_503_SERVICE_UNAVAILABLE, "parser_unavailable", exc) from exc


@router.get(
    "/{persona_id}/files/resolve",
    response_model=ResolvedRef,
    dependencies=[Depends(rate_limit("default"))],
)
async def resolve_file(
    persona_id: PersonaIdPath,
    request: Request,
    ref: str = Query(min_length=1, max_length=1024),
    conversation_id: str | None = Query(default=None, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> ResolvedRef:
    """The file and version ``ref`` names; registers a file from before FV0 the first time."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)
    resolved: ResolvedRef = await _run(
        partial(
            service.open_ref,
            owner_id=user.id,
            persona_id=persona_id,
            ref=ref,
            conversation_id=conversation_id,
        )
    )
    return resolved


def _owned_file(
    service: FileEditService, user: AuthenticatedUser, persona_id: str, file_id: str
) -> FileRef:
    return service.resolve(owner_id=user.id, persona_id=persona_id, file=_file_id(file_id))


@router.get(
    "/{persona_id}/files/{file_id}",
    response_model=FileDetail,
    dependencies=[Depends(rate_limit("default"))],
)
async def get_file(
    persona_id: PersonaIdPath,
    file_id: str,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> FileDetail:
    """The file and its head version."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)

    def _detail() -> FileDetail:
        file = _owned_file(service, user, persona_id, file_id)
        store = PostgresFileVersionStore(request.app.state.rls_engine, user.id)
        return FileDetail(file=file, head=store.version(file.file_id, file.head_version))

    detail: FileDetail = await asyncio.to_thread(_detail)
    return detail


@router.get(
    "/{persona_id}/files/{file_id}/versions",
    response_model=FileVersions,
    dependencies=[Depends(rate_limit("default"))],
)
async def list_file_versions(
    persona_id: PersonaIdPath,
    file_id: str,
    request: Request,
    after: int = Query(default=0, ge=0),
    limit: int = Query(default=MAX_LISTED_VERSIONS, ge=1, le=MAX_LISTED_VERSIONS),
    user: AuthenticatedUser = Depends(get_current_user),
) -> FileVersions:
    """The file's versions after version ``after``, oldest first, without operations."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)

    def _versions() -> FileVersions:
        file = _owned_file(service, user, persona_id, file_id)
        store = PostgresFileVersionStore(request.app.state.rls_engine, user.id)
        return FileVersions(
            file=file, versions=store.versions(file.file_id, after=after, limit=limit)
        )

    versions: FileVersions = await asyncio.to_thread(_versions)
    return versions


@router.get(
    "/{persona_id}/files/{file_id}/versions/{version}/content",
    dependencies=[Depends(rate_limit("default"))],
    response_class=Response,
    responses={
        200: {
            "description": "The version's bytes, typed by its name's extension.",
            "content": {"application/octet-stream": {}},
        },
        422: {"description": "An office file that fails its structure check; nothing sent."},
    },
)
async def get_file_version_content(
    persona_id: PersonaIdPath,
    file_id: str,
    version: int,
    request: Request,
    user: AuthenticatedUser = Depends(get_current_user),
) -> Response:
    """Version ``version``'s bytes, by the uploads serve route's rules."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)

    def _path() -> str:
        file = _owned_file(service, user, persona_id, file_id)
        store = PostgresFileVersionStore(request.app.state.rls_engine, user.id)
        return store.version(file.file_id, version).workspace_path

    path: str = await asyncio.to_thread(_path)
    return serve_workspace_file(request, owner_id=user.id, persona_id=persona_id, ref=path)


@router.post(
    "/{persona_id}/files/{file_id}/edits",
    response_model=EditResult,
    dependencies=[Depends(rate_limit("default"))],
    responses={
        409: {"description": "``base_version`` is not the head; the context carries it."},
        403: {"description": "Refused by the consent gate (never for the user's own edit)."},
        413: {"description": "The file, or the edit, is too large."},
        422: {"description": "The edit is refused, with its reason and sentence."},
    },
)
async def edit_file(
    persona_id: PersonaIdPath,
    file_id: str,
    edit: FileEdit,
    request: Request,
    conversation_id: str | None = Query(default=None, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> EditResult:
    """Apply the kind's ``FileEdit`` to the head, as the user."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)
    result: EditResult = await _run(
        partial(
            service.edit,
            owner_id=user.id,
            persona_id=persona_id,
            file=_file_id(file_id),
            edit=edit,
            actor=FileActor(source="user", actor_id=user.id, conversation_id=conversation_id),
        )
    )
    return result


@router.post(
    "/{persona_id}/files/{file_id}/rollback",
    response_model=EditResult,
    dependencies=[Depends(rate_limit("default"))],
    responses={
        409: {"description": "``base_version`` is not the head; the context carries it."},
        404: {"description": "No such file, or no such earlier version."},
    },
)
async def rollback_file(
    persona_id: PersonaIdPath,
    file_id: str,
    rollback: Rollback,
    request: Request,
    conversation_id: str | None = Query(default=None, max_length=128),
    user: AuthenticatedUser = Depends(get_current_user),
) -> EditResult:
    """Make a new head with version ``to_version``'s bytes, as the user."""
    _ensure_persona_visible(request, persona_id)
    service = _service(request)
    result: EditResult = await _run(
        partial(
            service.rollback,
            owner_id=user.id,
            persona_id=persona_id,
            file=_file_id(file_id),
            rollback=rollback,
            actor=FileActor(source="user", actor_id=user.id, conversation_id=conversation_id),
        )
    )
    return result

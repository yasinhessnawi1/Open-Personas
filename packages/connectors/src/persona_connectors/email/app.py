"""The email connector ASGI app (Spec C5, Group E) — the inbound webhook + issue routes.

The connector service (a separate process from persona-api, C1-D-1) runs this minimal
FastAPI app for the email channel. Two routes, injected-dependency-only (api-free):

- ``POST /email/webhook`` — a Postmark inbound-parse POST. **Security (D-C5-5, the B1→B2
  chain):** :func:`guard_inbound` runs **B1** (Basic-Auth, :mod:`_postmark.webhook`) and only
  on success invokes the handler that **parses** the body and dispatches ``on_inbound`` (which
  runs **B2**, the check of who sent it, then the flow). A forged / missing-auth POST returns
  **401 and the body is never parsed**: validate-before-parse. Postmark needs a 2xx or it
  retries, so this answers as soon as the mail is written down (R9-415); the persona reply is
  sent later via the REST client. **503** asks Postmark to send a mail again that was not taken.
- ``POST /v1/connectors/email/link`` — the authenticated issue route. **The owner is the
  verified Clerk JWT ``sub``, NEVER the request body** — a caller can only mint a code bound
  to THEIR account; the code is shown in the web app and emailed back.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from persona.errors import AuthenticationError
from persona.logging import get_logger

from persona_connectors._postmark.webhook import guard_inbound
from persona_connectors.email.inbound import missing_inbound_field, parse_inbound_email
from persona_connectors.errors import AccountErasedTokenError, EmailNotTakenError

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from persona.auth.jwt_verifier import AuthenticatedUser

    from persona_connectors._postmark.webhook import PostmarkWebhookAuth
    from persona_connectors.email.inbound import ParsedEmail

__all__ = ["build_email_app"]

_log = get_logger("connectors.email_app")

# The email-link token default TTL (the composition root passes the config value,
# ``config.email_link_token_ttl_minutes``); the default is only a test fallback.
_DEFAULT_LINK_TTL = timedelta(minutes=15)


def _now() -> datetime:
    return datetime.now(UTC)


def _fingerprint(identity: str) -> str:
    """A short one-way fingerprint of an email address — correlation, never the address."""
    return hashlib.sha256(identity.encode("utf-8")).hexdigest()[:12]


def build_email_app(
    *,
    webhook_auth: PostmarkWebhookAuth | None,
    on_inbound: Callable[[ParsedEmail], Awaitable[None]],
    issue_code: Callable[[str], Awaitable[str]],
    verify_jwt: Callable[[str], Awaitable[AuthenticatedUser]],
    destination: str | None = None,
    link_ttl: timedelta = _DEFAULT_LINK_TTL,
    now: Callable[[], datetime] = _now,
) -> FastAPI:
    """Build the email connector's ASGI app from injected dependencies (api-free).

    Args:
        webhook_auth: The Basic-Auth credential the Postmark webhook is configured with
            (``None`` ⇒ every inbound request is rejected — fail-closed, B1).
        on_inbound: Takes a parsed mail and returns without waiting for a turn
            (:meth:`~persona_connectors.email.inbox.EmailInbox.receive`).
        issue_code: ``owner_id`` → the OTP code to show the user (owner-bound).
        verify_jwt: The Clerk JWT verifier — bearer → :class:`AuthenticatedUser`.
        destination: The shared inbound address (``config.email_inbound_address``) — the
            PUBLIC address the reversed C5 flow tells the user to email the code to (C6-D-7);
            the issuing channel owns it (single source of truth). ``None`` omits the field.
        link_ttl: The OTP token TTL (``config.email_link_token_ttl_minutes``) — the response's
            server-authoritative ``expires_at`` is ``issue_time + link_ttl`` (C6-D-8).
        now: Tz-aware UTC clock for the inbound ``received_at`` + ``expires_at`` (injected for
            tests).
    """
    app = FastAPI(title="persona-connectors (email)")

    @app.post("/email/webhook")
    async def inbound(request: Request) -> JSONResponse:
        async def handle() -> bool:
            # Parsed ONLY after B1 passes (validate-before-parse). A malformed payload
            # (parse → None) is a 200 no-op — Postmark must not retry a bad body.
            #
            # R9-077 (observability first): this no-op used to be TOTALLY silent, so a
            # production drop showed as `POST /email/webhook 200` with nothing after it
            # and no way to tell an unparsable payload from a downstream early return.
            # Both outcomes now name themselves. Never the message content: the sender is
            # a sha256 fingerprint, and only field NAMES + envelope flags are logged.
            payload = await request.json()
            parsed = parse_inbound_email(payload, now=now())
            if parsed is None:
                _log.warning(
                    "email inbound dropped: payload could not be parsed "
                    "(missing_field={field} sender_present={sender_present})",
                    field=missing_inbound_field(payload) or "unknown",
                    sender_present=bool(payload.get("From") or payload.get("FromFull")),
                )
                return True
            _log.info(
                "email inbound parsed (fp={fp} persona_tag={tag} attachments={attachments}) "
                "— dispatching to the flow",
                fp=_fingerprint(parsed.inbound.sender_id),
                tag=parsed.envelope_persona_tag or "<none>",
                attachments=parsed.has_attachments,
            )
            await on_inbound(parsed)
            return True

        try:
            result = await guard_inbound(
                expected=webhook_auth,
                authorization=request.headers.get("Authorization"),
                handle=handle,
            )
        except EmailNotTakenError:
            return JSONResponse({"detail": "try again later"}, status_code=503)
        if result is None:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return JSONResponse({"status": "ok"}, status_code=200)

    @app.post("/v1/connectors/email/link")
    async def issue(request: Request) -> JSONResponse:
        # AUTHORIZATION boundary: the owner comes from the VERIFIED token, never the body.
        authorization = request.headers.get("Authorization", "")
        if not authorization.startswith("Bearer "):
            return JSONResponse({"detail": "missing bearer token"}, status_code=401)
        bearer = authorization.removeprefix("Bearer ").strip()
        try:
            user = await verify_jwt(bearer)
        except AccountErasedTokenError:
            # R9-284 T9 (review L6): a still-valid token for an erased account.
            return JSONResponse(
                {"error": "account_erased", "detail": "this account was deleted"},
                status_code=410,
            )
        except AuthenticationError:
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        code = await issue_code(user.id)
        body = {"code": code, "expires_at": (now() + link_ttl).isoformat()}
        if destination:
            body["destination"] = destination
        return JSONResponse(body)

    return app

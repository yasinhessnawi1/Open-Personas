"""Who sent an email, from the webhook to the reply (R9-411).

Real: the app's inbound route, the parser, the sender check, the email flow with its linking,
the shared flow and the connector. In memory: the link store, the conversations, Postmark's
send call and the turn. A mail is given as its header lines, in the order in which Postmark
lists them: its own lines, the mail's arrival, then the lines the mail came with.
"""

from __future__ import annotations

import base64
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona_connectors._postmark.webhook import PostmarkWebhookAuth
from persona_connectors.domain.conversation_model import ForegroundResult
from persona_connectors.domain.flow import SharedInboundFlow
from persona_connectors.domain.linking import LinkingService, LinkRecord, LinkToken
from persona_connectors.domain.resolution import InboundIdentityResolver
from persona_connectors.email.app import build_email_app
from persona_connectors.email.connector import EmailConnector
from persona_connectors.email.flow import EmailInboundFlow
from persona_connectors.email.linking import EmailLinkingService
from pydantic import SecretStr

if TYPE_CHECKING:
    from persona_connectors.domain.flow import TurnRequest

_NOW = datetime(2026, 12, 25, 12, 0, tzinfo=UTC)
_OURS = "personas@service.example"
_LINKED = "bob@example.com"
_STRANGER = "carol@example.com"
_ALIGNED = "DKIM_SIGNED,DKIM_VALID,DKIM_VALID_AU,SPF_PASS"
_NOT_ALIGNED = "DKIM_SIGNED,DKIM_VALID,SPF_PASS"


class _Links:
    """An in-memory link store: one address is linked, to ``owner_bob``."""

    def __init__(self) -> None:
        self.tokens: dict[str, LinkToken] = {}
        self.owners = {_LINKED: "owner_bob"}

    def create_token(self, token: LinkToken) -> None:
        self.tokens[token.token_hash] = token

    def get_token_by_hash(self, token_hash: str) -> LinkToken | None:
        return self.tokens.get(token_hash)

    def consume_token(self, token_hash: str, **_at: object) -> None:
        used = {"status": "consumed"}
        self.tokens[token_hash] = self.tokens[token_hash].model_copy(update=used)

    def bind_identity(self, *, platform_identity: str, owner_id: str, **_rest: object) -> None:
        self.owners[platform_identity] = owner_id

    def get_active_identity(self, *, platform: str, platform_identity: str) -> LinkRecord | None:
        owner_id = self.owners.get(platform_identity)
        return owner_id and LinkRecord(
            platform=platform,
            platform_identity=platform_identity,
            owner_id=owner_id,
            status="active",
            linked_at=_NOW,
        )


class _Conversations:
    def current_foreground(self, **_channel: object) -> None:
        return None

    def foreground(self, *, channel_key: str, **_rest: object) -> ForegroundResult:
        return ForegroundResult(conversation_id=channel_key, resumed=False)


class _Service:
    """The email channel as the composition root wires it, over the stand-ins."""

    def __init__(self) -> None:
        self.links = _Links()
        self.sent: list[tuple[str, str]] = []
        self.turns: list[str] = []
        linking = LinkingService(self.links)  # type: ignore[arg-type]
        self.codes = EmailLinkingService(linking=linking)
        flow = EmailInboundFlow(
            connector=EmailConnector(
                client=self,  # type: ignore[arg-type]
                from_address=_OURS,
                recipient_for=lambda _owner: None,
            ),
            linking=self.codes,
            shared=SharedInboundFlow(
                resolver=InboundIdentityResolver(linking),
                conversation_store=_Conversations(),  # type: ignore[arg-type]
                list_persona_names=lambda _owner: {"astrid": ["Astrid"]},
                run_turn=self._turn,
            ),
            now=lambda: _NOW,
        )
        self._http = TestClient(
            build_email_app(
                webhook_auth=PostmarkWebhookAuth(username="u", password=SecretStr("p")),
                on_inbound=flow.handle,
                issue_code=None,  # type: ignore[arg-type]
                verify_jwt=None,  # type: ignore[arg-type]
            )
        )

    async def send_email(self, *, to: str, text_body: str, **_rest: object) -> None:
        self.sent.append((to, text_body))

    async def _turn(self, request: TurnRequest) -> str:
        self.turns.append(request.owner_id)
        return f"an answer for {request.owner_id}"

    def code(self) -> str:
        return self.codes.issue_code(owner_id="owner_new", now=_NOW, ttl=timedelta(minutes=15))

    def receive(
        self,
        sender: str,
        text: str,
        *,
        scan: str | None = _ALIGNED,
        came_with: tuple[tuple[str, str], ...] = (),
    ) -> int:
        by_postmark = [("X-Spam-Status", "No"), ("X-Spam-Tests", scan)] if scan else []
        lines = [
            ("Received", "by in1.inbound.example (Postfix, from userid 996) id 47CC34"),
            *by_postmark,
            ("Received-SPF", "Pass (sender SPF authorized)"),
            ("Received", "from mail.example.com by in1.inbound.example"),
            *came_with,
            ("Message-ID", "<1@example.com>"),
        ]
        payload = {
            "From": sender,
            "FromFull": {"Email": sender, "Name": ""},
            "Subject": "Hello",
            "TextBody": text,
            "MessageID": "postmark-id",
            "Headers": [{"Name": name, "Value": value} for name, value in lines],
        }
        login = "Basic " + base64.b64encode(b"u:p").decode()
        return self._http.post(
            "/email/webhook", json=payload, headers={"Authorization": login}
        ).status_code


def test_a_genuine_mail_is_answered_and_a_genuine_code_links() -> None:
    """The control for everything below: the same mails go through when the sender is genuine."""
    service = _Service()
    assert service.receive(_LINKED, "How are you?") == 200
    assert service.turns == ["owner_bob"]
    assert service.sent == [(_LINKED, "an answer for owner_bob")]

    assert service.receive(_STRANGER, service.code()) == 200
    assert service.links.owners[_STRANGER] == "owner_new"


@pytest.mark.parametrize(
    ("scan", "came_with"),
    [
        (_NOT_ALIGNED, ()),
        (_NOT_ALIGNED, (("Authentication-Results", "mx.example.com; dmarc=pass"),)),
        (_NOT_ALIGNED, (("X-Spam-Tests", "DKIM_VALID_AU"),)),
        (None, (("X-Spam-Tests", "DKIM_VALID_AU"),)),
    ],
    ids=["not aligned", "another line says pass", "the scan line twice", "not scanned"],
)
def test_a_sender_that_postmark_did_not_confirm_gets_no_turn_no_link_and_no_reply(
    scan: str | None, came_with: tuple[tuple[str, str], ...]
) -> None:
    service = _Service()
    code = service.code()
    assert service.receive(_LINKED, "How are you?", scan=scan, came_with=came_with) == 200
    assert service.receive(_STRANGER, code, scan=scan, came_with=came_with) == 200
    assert service.turns == []
    assert service.links.owners == {_LINKED: "owner_bob"}
    assert service.sent == []


@pytest.mark.parametrize(
    "sender",
    [_OURS, "Personas@Service.example", "personas+astrid@service.example"],
    ids=["as it is", "other capitals", "with a persona tag"],
)
def test_a_mail_from_the_services_own_address_is_dropped(sender: str) -> None:
    """Even a genuine one: the service never links itself and never answers itself."""
    service = _Service()
    assert service.receive(sender, service.code()) == 200
    assert service.links.owners == {_LINKED: "owner_bob"}

    service.links.owners[sender.lower()] = "owner_new"  # a link from before this check
    assert service.receive(sender, "How are you?") == 200
    assert service.turns == []
    assert service.sent == []


def test_another_address_at_the_services_domain_is_not_dropped() -> None:
    service = _Service()
    service.links.owners["bob@service.example"] = "owner_new"
    assert service.receive("bob@service.example", "How are you?") == 200
    assert service.turns == ["owner_new"]

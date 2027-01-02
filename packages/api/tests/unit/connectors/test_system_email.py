"""The api sends an email from the product through the connectors it hosts (R9-456).

The real email connector and Postmark client over a fake transport: nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from persona_api.background.connectors_host import EmbeddedConnectors
from persona_api.services.origination_delivery import ChannelDeliverers
from persona_connectors._postmark.client import PostmarkClient
from persona_connectors.email.connector import EmailConnector
from persona_connectors.errors import PostmarkApiError
from persona_connectors.service import ConnectorsBundle
from pydantic import SecretStr


def _send(deliverers: dict[str, Any], http: httpx.AsyncClient) -> bool:
    host = EmbeddedConnectors(
        ConnectorsBundle(
            deliverers=deliverers,
            runners={},
            http_app=None,
            idle_sweep=None,
            channels=ChannelDeliverers(),
        ),
        http=http,
    )
    return asyncio.run(host.send_system_email(to="me@example.test", subject="S", text="T"))


def _email(http: httpx.AsyncClient, inbound: str | None = None) -> EmailConnector:
    return EmailConnector(
        client=PostmarkClient(server_token=SecretStr("t"), http=http),
        from_address="in@example.test",
        inbound_address=inbound,
        recipient_for=lambda _owner: None,
    )


def test_it_goes_out_from_the_product_to_that_address() -> None:
    sent: list[dict[str, Any]] = []

    def _postmark(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ErrorCode": 0, "MessageID": "m"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(_postmark))

    assert _send({"telegram": object(), "email": _email(http)}, http) is True
    (mail,) = sent
    assert (mail["To"], mail["Subject"], mail["TextBody"]) == ("me@example.test", "S", "T")
    assert mail["From"] == "Open Personas <in@example.test>"


def test_an_answer_to_it_reaches_the_sender_and_not_a_persona() -> None:
    sent: list[dict[str, Any]] = []

    def _postmark(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"ErrorCode": 0, "MessageID": "m"})

    http = httpx.AsyncClient(transport=httpx.MockTransport(_postmark))

    assert _send({"email": _email(http, inbound="personas@example.test")}, http) is True
    (mail,) = sent
    assert mail["From"] == "Open Personas <in@example.test>"
    assert "ReplyTo" not in mail


def test_without_the_email_channel_it_says_so() -> None:
    assert _send({"telegram": object()}, httpx.AsyncClient()) is False


def test_a_refused_email_raises() -> None:
    http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(422, json={"ErrorCode": 300}))
    )
    with pytest.raises(PostmarkApiError):
        _send({"email": _email(http)}, http)

"""Unit tests for the open-core edition seams (Spec 33, Cluster A).

No DB, no network. Covers edition selection, the OwnerResolver / CreditsPolicy
impls, and the public-no-auth safety guard.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from persona_api.config import APIConfig, Edition
from persona_api.editions import (
    CloudOwnerResolver,
    CommunityOwnerResolver,
    MeteredCreditsPolicy,
    UnlimitedCreditsPolicy,
    build_background_gate,
    build_background_hold,
    build_credits_policy,
    build_owner_resolver,
    check_gateway_edition_posture,
    check_public_noauth_guard,
)
from persona_api.editions.guard import _is_loopback
from persona_api.errors import CloudGatewayNotVettedError, PublicNoAuthRefusedError
from persona_api.services.background_limit import BackgroundGate, always_open


def test_edition_defaults_to_community(monkeypatch: pytest.MonkeyPatch) -> None:
    # The session autouse fixture sets PERSONA_EDITION=cloud; clear it to see the
    # product default.
    monkeypatch.delenv("PERSONA_EDITION", raising=False)
    assert APIConfig().edition is Edition.community


def test_edition_env_override_selects_cloud(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_EDITION", "cloud")
    assert APIConfig().edition is Edition.cloud


def test_explicit_kwarg_overrides_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PERSONA_EDITION", "cloud")
    assert APIConfig(edition=Edition.community).edition is Edition.community


def test_build_owner_resolver_selects_by_edition() -> None:
    cloud = build_owner_resolver(APIConfig(edition=Edition.cloud))
    community = build_owner_resolver(APIConfig(edition=Edition.community))
    assert isinstance(cloud, CloudOwnerResolver)
    assert isinstance(community, CommunityOwnerResolver)


def test_build_credits_policy_selects_by_edition() -> None:
    cloud = build_credits_policy(APIConfig(edition=Edition.cloud))
    community = build_credits_policy(APIConfig(edition=Edition.community))
    assert isinstance(cloud, MeteredCreditsPolicy)
    assert isinstance(community, UnlimitedCreditsPolicy)


def test_the_background_limit_is_off_until_it_is_switched_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PERSONA_BACKGROUND_LIMIT_ENABLED", raising=False)
    assert APIConfig(edition=Edition.cloud).background_limit_enabled is False
    monkeypatch.setenv("PERSONA_BACKGROUND_LIMIT_ENABLED", "true")
    assert APIConfig(edition=Edition.cloud).background_limit_enabled is True


@pytest.mark.parametrize(
    ("edition", "enabled"),
    [(Edition.cloud, False), (Edition.community, False), (Edition.community, True)],
)
def test_without_the_limit_the_gate_is_open_and_asks_nothing(
    edition: Edition,
    enabled: bool,  # noqa: FBT001
) -> None:
    untouched = object()  # any query or write on it would raise
    gate = build_background_gate(
        APIConfig(edition=edition, background_limit_enabled=enabled),
        rls_engine=untouched,  # type: ignore[arg-type]
    )
    assert gate is always_open
    assert gate("somebody") is True
    hold = build_background_hold(
        APIConfig(edition=edition, background_limit_enabled=enabled),
        rls_engine=untouched,  # type: ignore[arg-type]
    )
    assert hold is None


def test_the_cloud_with_the_flag_on_has_the_limit() -> None:
    gate = build_background_gate(
        APIConfig(edition=Edition.cloud, background_limit_enabled=True),
        rls_engine=object(),  # type: ignore[arg-type]
    )
    assert isinstance(getattr(gate, "__self__", None), BackgroundGate)


@pytest.mark.asyncio
async def test_community_owner_resolver_returns_fixed_owner() -> None:
    resolver = CommunityOwnerResolver(owner_id="local-owner", email="local@localhost")

    async def _never(_token: str) -> object:  # pragma: no cover - must not be called
        raise AssertionError("community resolver must not verify a token")

    user = await resolver.resolve(object(), _never)  # type: ignore[arg-type]
    assert user.id == "local-owner"
    assert user.email == "local@localhost"


def test_unlimited_credits_policy_is_a_noop() -> None:
    policy = UnlimitedCreditsPolicy()
    eng = object()  # never touched — the policy ignores the engine
    assert policy.require_credits(rls_engine=eng, user_id="x") > 0  # type: ignore[arg-type]
    assert policy.get_balance(rls_engine=eng, user_id="x") > 0  # type: ignore[arg-type]
    # deduct/refund never raise and never touch the DB
    assert policy.deduct(rls_engine=eng, user_id="x", amount=1000, reason="t") > 0  # type: ignore[arg-type]
    assert (
        policy.refund(
            rls_engine=eng, user_id="x", amount=1000, reason="t", hold_key="h", billing_key="b"
        )
        > 0
    )  # type: ignore[arg-type]
    assert policy.list_usage(rls_engine=eng, user_id="x", limit=10, offset=0) == []  # type: ignore[arg-type]
    assert policy.list_turn_usage(rls_engine=eng, limit=10, offset=0) == []  # type: ignore[arg-type]
    # Nothing is metered, so nothing was spent and there is no amount to compare it with.
    month = policy.month_usage(
        rls_engine=eng,  # type: ignore[arg-type]
        user_id="x",
        now=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
    )
    assert (month.month_credits, month.spent, month.background_used) == (None, (), 0)
    assert month.month.start == datetime(2026, 12, 1, tzinfo=UTC)


@pytest.mark.parametrize(
    ("host", "loopback"),
    [
        ("127.0.0.1", True),
        ("::1", True),
        ("localhost", True),
        ("", True),
        ("127.0.0.5", True),
        ("0.0.0.0", False),
        ("::", False),
        ("192.168.1.10", False),
        ("api.example.com", False),
    ],
)
def test_is_loopback(host: str, loopback: bool) -> None:
    assert _is_loopback(host) is loopback


def test_guard_refuses_community_noauth_on_public_bind() -> None:
    config = APIConfig(edition=Edition.community, host="0.0.0.0", allow_public_noauth=False)
    with pytest.raises(PublicNoAuthRefusedError):
        check_public_noauth_guard(config)


def test_guard_allows_community_on_loopback() -> None:
    check_public_noauth_guard(
        APIConfig(edition=Edition.community, host="127.0.0.1", allow_public_noauth=False)
    )


def test_guard_allows_public_bind_with_explicit_optin() -> None:
    check_public_noauth_guard(
        APIConfig(edition=Edition.community, host="0.0.0.0", allow_public_noauth=True)
    )


def test_guard_never_gates_cloud() -> None:
    # cloud has an auth wall; a public bind is expected and allowed.
    check_public_noauth_guard(
        APIConfig(edition=Edition.cloud, host="0.0.0.0", allow_public_noauth=False)
    )


# -- N1 (D-N1-7): the Docker MCP Gateway edition posture ----------------------

_GW_URL = "http://gateway.internal:8811/mcp"


def test_gateway_no_url_is_a_noop_in_any_edition() -> None:
    # No gateway configured → nothing to gate (fail-soft), regardless of edition.
    check_gateway_edition_posture(APIConfig(edition=Edition.cloud), gateway_url="")
    check_gateway_edition_posture(APIConfig(edition=Edition.community), gateway_url="")


def test_gateway_community_is_fully_enabled_even_with_a_url() -> None:
    # Community = the full local integration; the user runs their own gateway. No gate.
    check_gateway_edition_posture(
        APIConfig(edition=Edition.community, allow_cloud_gateway=False), gateway_url=_GW_URL
    )


def test_gateway_cloud_refuses_without_vetting_ack() -> None:
    # Cloud + a gateway URL but no explicit ack → refuse to start (D-N1-7).
    with pytest.raises(CloudGatewayNotVettedError):
        check_gateway_edition_posture(
            APIConfig(edition=Edition.cloud, allow_cloud_gateway=False), gateway_url=_GW_URL
        )


def test_gateway_cloud_allowed_with_explicit_vetting_ack() -> None:
    # Cloud + the explicit vetted-shared ack → warn + proceed (connect-only-to-vetted).
    check_gateway_edition_posture(
        APIConfig(edition=Edition.cloud, allow_cloud_gateway=True), gateway_url=_GW_URL
    )


def test_create_app_wires_the_gateway_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    # The guard is actually called at startup: cloud + a gateway URL (from env) + no ack
    # → create_app refuses before any further wiring. Proves it's not dead code.
    from persona_api.app import create_app

    monkeypatch.setenv("PERSONA_DOCKER_MCP_GATEWAY_URL", _GW_URL)
    monkeypatch.delenv("PERSONA_ALLOW_CLOUD_GATEWAY", raising=False)
    # The cloud-config guard (Spec R2) runs before the gateway guard, so give this
    # cloud config a valid DSN/audience pair to reach the gateway assertion under test.
    with pytest.raises(CloudGatewayNotVettedError):
        create_app(
            APIConfig(
                edition=Edition.cloud,
                allow_cloud_gateway=False,
                database_url="postgresql+psycopg://super@db/persona",
                app_database_url="postgresql+psycopg://persona_app@db/persona",
                jwt_audience="persona-api",
            )
        )

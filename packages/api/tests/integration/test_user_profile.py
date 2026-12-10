"""Integration: the K6 profile surface — ``GET`` / ``PATCH /v1/me/profile``.

Drives the real app + Docker Postgres (migrated to head, so migration 028's
``first_name``/``last_name`` columns exist) with a fake verifier. Asserts: a fresh
account is null-safe (no name), a PATCH sets/clears/partial-updates the name,
names are normalised, and a caller can only ever touch their own row.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.middleware.rls_context import make_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration


def _auth(uid: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {uid}"}


@pytest.fixture
def client(
    migrated_engine: Engine,  # noqa: ARG001 — ensures schema (incl. migration 028) is at head
    tmp_path: object,
) -> Iterator[TestClient]:
    import os

    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    cfg = APIConfig(app_database_url=app_url, audit_root=str(tmp_path) + "/audit")
    app = create_app(cfg)

    async def _verify(token: str) -> AuthenticatedUser:
        # The bearer token IS the user id; email carried so the row's email is real.
        return AuthenticatedUser(id=token, email=f"{token}@example.test")

    with TestClient(app) as c:
        app.state.verify_token = _verify
        if hasattr(app.state, "tier_registry"):
            app.state.tier_registry = None
        yield c
        # Clean up any users this test provisioned (ensure_user auto-creates them).
        su = make_rls_engine(os.environ["DATABASE_URL"])
        with su.begin() as conn:
            conn.execute(text("DELETE FROM users WHERE id LIKE 'k6_%'"))
        su.dispose()


def test_fresh_account_is_null_safe(client: TestClient) -> None:
    r = client.get("/v1/me/profile", headers=_auth("k6_nameless"))
    assert r.status_code == 200
    body = r.json()
    assert body["id"] == "k6_nameless"
    assert body["first_name"] is None
    assert body["last_name"] is None
    assert body["email"] == "k6_nameless@example.test"


def test_patch_sets_then_get_reflects(client: TestClient) -> None:
    uid = "k6_ada"
    r = client.patch(
        "/v1/me/profile",
        json={"first_name": "Ada", "last_name": "Lovelace"},
        headers=_auth(uid),
    )
    assert r.status_code == 200
    assert r.json()["first_name"] == "Ada"
    assert r.json()["last_name"] == "Lovelace"

    got = client.get("/v1/me/profile", headers=_auth(uid)).json()
    assert got["first_name"] == "Ada"
    assert got["last_name"] == "Lovelace"


def test_patch_partial_leaves_other_field_untouched(client: TestClient) -> None:
    uid = "k6_partial"
    client.patch(
        "/v1/me/profile",
        json={"first_name": "Grace", "last_name": "Hopper"},
        headers=_auth(uid),
    )
    # Only last_name provided → first_name must be unchanged.
    r = client.patch("/v1/me/profile", json={"last_name": "H."}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["first_name"] == "Grace"
    assert r.json()["last_name"] == "H."


def test_patch_explicit_null_clears(client: TestClient) -> None:
    uid = "k6_clear"
    client.patch(
        "/v1/me/profile",
        json={"first_name": "Alan", "last_name": "Turing"},
        headers=_auth(uid),
    )
    r = client.patch("/v1/me/profile", json={"first_name": None}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["first_name"] is None
    assert r.json()["last_name"] == "Turing"  # untouched


def test_empty_patch_is_noop_read(client: TestClient) -> None:
    uid = "k6_noop"
    client.patch("/v1/me/profile", json={"first_name": "Edsger"}, headers=_auth(uid))
    r = client.patch("/v1/me/profile", json={}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["first_name"] == "Edsger"


def test_name_is_normalised(client: TestClient) -> None:
    uid = "k6_norm"
    r = client.patch(
        "/v1/me/profile",
        json={"first_name": "  \n Katherine \t "},
        headers=_auth(uid),
    )
    assert r.status_code == 200
    assert r.json()["first_name"] == "Katherine"


def test_whitespace_only_name_reads_unset(client: TestClient) -> None:
    uid = "k6_blank"
    r = client.patch("/v1/me/profile", json={"first_name": "   "}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["first_name"] is None


def test_overlong_name_rejected_422(client: TestClient) -> None:
    r = client.patch("/v1/me/profile", json={"first_name": "x" * 101}, headers=_auth("k6_long"))
    assert r.status_code == 422


def test_caller_only_touches_own_row(client: TestClient) -> None:
    # A patches their name; B patches theirs; neither sees the other's.
    client.patch("/v1/me/profile", json={"first_name": "AliceA"}, headers=_auth("k6_iso_a"))
    client.patch("/v1/me/profile", json={"first_name": "BobB"}, headers=_auth("k6_iso_b"))
    a = client.get("/v1/me/profile", headers=_auth("k6_iso_a")).json()
    b = client.get("/v1/me/profile", headers=_auth("k6_iso_b")).json()
    assert a["first_name"] == "AliceA"
    assert b["first_name"] == "BobB"


# -- preferred_model: the sticky last-choice default (Spec M1, M1-T6) --------


def test_fresh_account_has_null_preferred_model(client: TestClient) -> None:
    r = client.get("/v1/me/profile", headers=_auth("k6_pm_fresh"))
    assert r.status_code == 200
    assert r.json()["preferred_model"] is None  # → the loop's tier-resolved default


def test_patch_sets_preferred_model_then_get_reflects(client: TestClient) -> None:
    uid = "k6_pm_set"
    r = client.patch("/v1/me/profile", json={"preferred_model": "z-ai/glm-4.6"}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["preferred_model"] == "z-ai/glm-4.6"
    got = client.get("/v1/me/profile", headers=_auth(uid)).json()
    assert got["preferred_model"] == "z-ai/glm-4.6"


def test_patch_null_clears_preferred_model(client: TestClient) -> None:
    uid = "k6_pm_clear"
    client.patch("/v1/me/profile", json={"preferred_model": "openai/gpt-5"}, headers=_auth(uid))
    r = client.patch("/v1/me/profile", json={"preferred_model": None}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["preferred_model"] is None


def test_patch_omitting_preferred_model_leaves_it_unchanged(client: TestClient) -> None:
    uid = "k6_pm_partial"
    client.patch(
        "/v1/me/profile",
        json={"preferred_model": "anthropic/claude-sonnet-4.6"},
        headers=_auth(uid),
    )
    # A PATCH that touches an unrelated field must not disturb the sticky choice.
    r = client.patch("/v1/me/profile", json={"first_name": "Ada"}, headers=_auth(uid))
    assert r.status_code == 200
    assert r.json()["preferred_model"] == "anthropic/claude-sonnet-4.6"
    assert r.json()["first_name"] == "Ada"


def test_blank_preferred_model_rejected_422(client: TestClient) -> None:
    r = client.patch(
        "/v1/me/profile", json={"preferred_model": "   "}, headers=_auth("k6_pm_blank")
    )
    assert r.status_code == 422


def test_empty_string_preferred_model_rejected_422(client: TestClient) -> None:
    r = client.patch("/v1/me/profile", json={"preferred_model": ""}, headers=_auth("k6_pm_empty"))
    assert r.status_code == 422


def test_overlong_preferred_model_rejected_422(client: TestClient) -> None:
    r = client.patch(
        "/v1/me/profile", json={"preferred_model": "x" * 257}, headers=_auth("k6_pm_long")
    )
    assert r.status_code == 422


# --- D-OWNER-12-10-b ruling 8: the sensitive-data answer, on Postgres ------------------


def test_the_sensitive_data_answer_is_stored_read_back_and_changed(client: TestClient) -> None:
    uid = "k6_consent"
    assert client.get("/v1/me/profile", headers=_auth(uid)).json()["sensitive_data_consent"] is None

    given = client.put(
        "/v1/me/sensitive-data-consent",
        json={"choice": "agreed", "wording_version": "sensitive-data-2026-12-10"},
        headers=_auth(uid),
    )
    assert given.status_code == 200
    read = client.get("/v1/me/profile", headers=_auth(uid)).json()
    assert read["sensitive_data_consent"] == "agreed"
    assert read["sensitive_data_consent_version"] == "sensitive-data-2026-12-10"
    assert read["sensitive_data_consent_at"] is not None

    withdrawn = client.put(
        "/v1/me/sensitive-data-consent",
        json={"choice": "declined", "wording_version": "sensitive-data-2026-12-10"},
        headers=_auth(uid),
    )
    assert withdrawn.status_code == 200
    assert withdrawn.json()["sensitive_data_consent"] == "declined"
    assert withdrawn.json()["sensitive_data_consent_at"] >= read["sensitive_data_consent_at"]

    # Both answers are in the history, written through the app role under the caller's RLS.
    import os

    su = make_rls_engine(os.environ["DATABASE_URL"])
    try:
        with su.connect() as conn:
            history = conn.execute(
                text(
                    "SELECT choice FROM sensitive_data_consent_history "
                    "WHERE owner_id = :u ORDER BY answered_at"
                ),
                {"u": uid},
            ).all()
    finally:
        su.dispose()
    assert [r[0] for r in history] == ["agreed", "declined"]


def test_the_database_refuses_any_other_answer(client: TestClient) -> None:
    """The request schema refuses it first; the CHECK is the second, independent guard."""
    import os

    from sqlalchemy.exc import IntegrityError

    uid = "k6_check"
    client.get("/v1/me/profile", headers=_auth(uid))  # provisions the row
    su = make_rls_engine(os.environ["DATABASE_URL"])
    try:
        with pytest.raises(IntegrityError), su.begin() as conn:
            conn.execute(
                text("UPDATE users SET sensitive_data_consent = 'maybe' WHERE id = :u"),
                {"u": uid},
            )
    finally:
        su.dispose()

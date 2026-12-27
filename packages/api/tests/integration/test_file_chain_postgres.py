"""Spec FV0 T16, Postgres: the real chain (criterion 7) and the criterion 4 proof.

The hosted app as the app role under RLS: its Postgres store, local ``FileStorage``, real
worker pool, real channel, and the Postgres tool audit (``tool_audit_events``), the real
chat route and loop, with only the model scripted. The cases are ``_file_chain``'s, the
same the community suite runs (``tests/test_file_chain.py``).
"""

# ruff: noqa: PLC0415 - imports local to the fixture.
from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any

import pytest
from _file_chain import (
    KINDS,
    Chain,
    KindCase,
    check_a_by_name_and_a_staged_ref_record_no_version_at_their_path,
    check_a_mangled_delete_leaves_the_bytes,
    check_a_stale_edit_is_refused_with_the_head,
    check_a_user_rollback_is_the_personas_next_read,
    check_both_doors_refuse_an_upload_in_lockstep,
    check_the_chain,
    check_the_path_in_the_prompt_edits_the_document,
)
from fastapi.testclient import TestClient
from persona_api.app import create_app
from persona_api.auth import AuthenticatedUser
from persona_api.config import APIConfig
from persona_api.middleware.rls_context import make_rls_engine
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from sqlalchemy import Engine

pytestmark = pytest.mark.integration

_A = "u_chain_a"
_YAML = (
    "schema_version: '1.0'\n"
    "identity:\n"
    "  name: Astrid\n"
    "  role: assistant\n"
    "  background: Helps.\n"
    "  language_default: en\n"
    "  constraints: []\n"
    "tools:\n"
    "  - file_read\n"
    "  - file_write\n"
)


@pytest.fixture
def chain(
    migrated_engine: Engine,  # noqa: ARG001 - the schema and grants
    embedder: Any,  # noqa: ANN401
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[Chain]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set")
    from persona_api.services import persona_service

    monkeypatch.setattr(persona_service, "default_embedder", lambda *_a, **_k: embedder)
    app = create_app(
        APIConfig(
            app_database_url=app_url,
            audit_root=str(tmp_path / "audit"),
            audit_backend="postgres",
            workspace_root=tmp_path / "workspace",
        )
    )

    async def _verify(token: str) -> AuthenticatedUser:
        return AuthenticatedUser(id=token, email=None)

    headers = {"Authorization": f"Bearer {_A}"}
    with TestClient(app) as client:
        app.state.verify_token = _verify
        app.state.embedder = embedder
        su = make_rls_engine(os.environ["DATABASE_URL"])
        with su.begin() as conn:
            conn.execute(
                text("INSERT INTO users (id, email) VALUES (:i, :e) ON CONFLICT DO NOTHING"),
                {"i": _A, "e": f"{_A}@x.test"},
            )
        r = client.post("/v1/personas", json={"yaml": _YAML}, headers=headers)
        assert r.status_code == 201, r.text
        pid = str(r.json()["id"])
        r = client.post(f"/v1/personas/{pid}/conversations", json={"title": ""}, headers=headers)
        assert r.status_code == 201, r.text

        def _audit() -> list[dict[str, Any]]:
            with su.connect() as conn:
                rows = conn.execute(
                    text(
                        "SELECT tool_name, action, resource, persona_id, metadata "
                        "FROM tool_audit_events WHERE persona_id = :p ORDER BY timestamp"
                    ),
                    {"p": pid},
                ).mappings()
                return [dict(row) for row in rows]

        yield Chain(
            client,
            owner=_A,
            persona_id=pid,
            conversation_id=str(r.json()["id"]),
            audit=_audit,
            headers=headers,
        )
        with su.begin() as conn:
            conn.execute(text("DELETE FROM tool_audit_events WHERE persona_id = :p"), {"p": pid})
            conn.execute(text("DELETE FROM audit_log WHERE user_id = :a"), {"a": _A})
            conn.execute(text("DELETE FROM users WHERE id = :a"), {"a": _A})
        su.dispose()


@pytest.mark.parametrize("case", KINDS, ids=[c.kind for c in KINDS])
def test_the_chain_for_every_kind(chain: Chain, case: KindCase) -> None:
    check_the_chain(chain, case)


def test_a_user_rollback_is_the_personas_next_read(chain: Chain) -> None:
    check_a_user_rollback_is_the_personas_next_read(chain)


def test_a_stale_edit_is_refused_with_the_head(chain: Chain) -> None:
    check_a_stale_edit_is_refused_with_the_head(chain)


def test_both_doors_refuse_an_upload_in_lockstep(chain: Chain) -> None:
    check_both_doors_refuse_an_upload_in_lockstep(chain)


def test_a_by_name_and_a_staged_ref_record_no_version_at_their_path(chain: Chain) -> None:
    check_a_by_name_and_a_staged_ref_record_no_version_at_their_path(chain)


def test_the_path_in_the_prompt_edits_the_document(chain: Chain) -> None:
    check_the_path_in_the_prompt_edits_the_document(chain)


def test_a_mangled_delete_leaves_the_bytes(chain: Chain) -> None:
    check_a_mangled_delete_leaves_the_bytes(chain)

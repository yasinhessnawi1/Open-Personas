"""Deleting a conversation deletes its documents' text in the same transaction, on Postgres.

The hosted role sees document text only through its conversation. An upload that ended after the
route removed the documents, and before the row was gone, left text that nothing could reach.
"""

from __future__ import annotations

import os
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import pytest
from persona.errors import MemoryOwnerMissingError
from persona.schema.documents import DocumentChunk, make_document_chunk_id
from persona.stores.document_store import DocumentStore
from persona.stores.postgres import PostgresBackend
from persona_api.middleware.rls_context import current_user_id, make_rls_engine
from persona_api.services import chat_service
from sqlalchemy import text

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine
    from tests.conftest import HashEmbedder384

pytestmark = pytest.mark.integration

_OWNER = "u_doc_text"
_PERSONA = "persona_d0cd0cd0cd0cd0cd0cd0cd0cd0cd0cd0"
_CONV = "conv_doc_text"
_OTHER = "conv_doc_text_other"


@pytest.fixture
def rls(migrated_engine: Engine) -> Iterator[Engine]:
    app_url = os.environ.get("APP_DATABASE_URL")
    if not app_url:
        pytest.skip("APP_DATABASE_URL not set; skipping the document text test")
    with migrated_engine.begin() as conn:
        conn.execute(
            text("INSERT INTO users (id, email) VALUES (:o, 'doctext@x.test')"), {"o": _OWNER}
        )
        conn.execute(
            text("INSERT INTO personas (id, owner_id, yaml) VALUES (:p, :o, 'x: 1')"),
            {"p": _PERSONA, "o": _OWNER},
        )
        for conversation in (_CONV, _OTHER):
            conn.execute(
                text("INSERT INTO conversations (id, owner_id, persona_id) VALUES (:c, :o, :p)"),
                {"c": conversation, "o": _OWNER, "p": _PERSONA},
            )
    engine = make_rls_engine(app_url)
    token = current_user_id.set(_OWNER)
    try:
        yield engine
    finally:
        current_user_id.reset(token)
        engine.dispose()


def _write(store: DocumentStore, conversation_id: str) -> None:
    store.write(
        conversation_id,
        [
            DocumentChunk(
                id=make_document_chunk_id(conversation_id, "lease-1a2b3c4d", 0),
                text="The lease runs for a year.",
                doc_ref="lease-1a2b3c4d",
                format="txt",
                title="lease.txt",
                created_at=datetime(2026, 12, 25, 12, 0, tzinfo=UTC),
            )
        ],
    )


def _stored(admin: Engine) -> set[str]:
    """Which conversations have document text, seen past row level security."""
    with admin.connect() as conn:
        rows = conn.execute(
            text("SELECT persona_id FROM memory_chunks WHERE kind = 'document'")
        ).scalars()
        return {str(row) for row in rows}


def test_the_text_of_a_deleted_conversations_documents_goes_with_the_row(
    rls: Engine, migrated_engine: Engine, embedder: HashEmbedder384
) -> None:
    store = DocumentStore(backend=PostgresBackend(engine=rls, embedder=embedder))
    _write(store, _CONV)
    _write(store, _OTHER)
    assert _stored(migrated_engine) == {_CONV, _OTHER}

    chat_service.delete_conversation(rls_engine=rls, conversation_id=_CONV)

    assert _stored(migrated_engine) == {_OTHER}
    with pytest.raises(MemoryOwnerMissingError):
        _write(store, _CONV)
    assert _stored(migrated_engine) == {_OTHER}

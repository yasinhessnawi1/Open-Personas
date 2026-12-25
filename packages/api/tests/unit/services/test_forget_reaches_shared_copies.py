"""Forgetting a concept everywhere includes what the person told a persona shared with them."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import pytest
from persona_api.db.models import forgotten_conversations
from persona_api.services import memory_service
from persona_api.services import shared_persona_service as service

sys.path.insert(0, str(Path(__file__).parent))
from _shared_seed import (  # noqa: E402
    MEMBER,
    MEMBERS_OWN,
    OWNER,
    PERSONA,
    make_engine,
    scalar,
)

if TYPE_CHECKING:
    from collections.abc import Iterator

    from sqlalchemy import Engine

_SAID = "my dog is called Balto"


class _Episodic:
    """Holds text by persona and chunk id, and finds what is word for word the same."""

    held: dict[str, dict[str, str]]

    def __init__(self, **_kwargs: Any) -> None:  # noqa: ANN401
        pass

    def query(self, persona_id: str, text: str, top_k: int) -> list[Any]:
        found = [
            SimpleNamespace(id=chunk_id, text=held, distance=0.0 if held == text else 1.0)
            for chunk_id, held in self.held.get(persona_id, {}).items()
        ]
        return found[:top_k]

    def remove_documents(self, persona_id: str, chunk_ids: list[str]) -> None:
        for chunk_id in chunk_ids:
            self.held.get(persona_id, {}).pop(chunk_id, None)


class _Graph:
    def get_node(self, _owner_id: str, _node_id: str) -> Any:  # noqa: ANN401
        return SimpleNamespace(content=_SAID)

    def delete_node(self, _owner_id: str, _node_id: str) -> bool:
        return True


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    found = make_engine(tmp_path)
    with found.begin() as conn:
        forgotten_conversations.create(conn)  # the hosted edition has it
    yield found
    found.dispose()


@pytest.mark.parametrize("ended", [False, True], ids=["active", "ended"])
def test_a_turn_with_a_copy_is_offered_and_deleted(
    engine: Engine, monkeypatch: pytest.MonkeyPatch, ended: bool
) -> None:
    service.start_sharing(engine, owner_id=OWNER, persona_id=PERSONA, owner_name="Ada")
    token = service.create_invite(engine, owner_id=OWNER, persona_id=PERSONA).token
    copy_id = service.accept_invite(engine, token=token, user_id=MEMBER, member_name="Bo")
    if ended:
        service.leave(engine, user_id=MEMBER, copy_id=copy_id)
    turns = {p: f"{p}::episodic::claude_{'a' * 32}" for p in (copy_id, MEMBERS_OWN)}
    _Episodic.held = {
        p: {turn: _SAID, f"{turn}_0": "a fact of it", f"{p}::other": "something else"}
        for p, turn in turns.items()
    }
    monkeypatch.setattr(memory_service, "EpisodicStore", _Episodic)
    monkeypatch.setattr(memory_service, "_member_texts", lambda *_a: [])
    where: dict[str, Any] = {
        "graph_store": _Graph(),
        "memory_backend": object(),
        "audit_logger": object(),
        "rls_engine": engine,
        "owner_id": MEMBER,
        "node_id": "n1",
    }

    offered = memory_service.forget_preview(**where, floor=0.5)
    assert {(c.persona_id, c.chunk_id) for c in offered} == set(turns.items())
    assert {c.persona_name for c in offered} == {"Astrid"}
    renamed = memory_service.forget_preview(**where, floor=0.5, shared_names={copy_id: "Nora"})
    assert {(c.persona_id, c.persona_name) for c in renamed} == {
        (copy_id, "Nora"),
        (MEMBERS_OWN, "Astrid"),
    }

    memory_service.forget(**where, episodic=[(c.persona_id, c.chunk_id) for c in offered])
    assert _Episodic.held == {p: {f"{p}::other": "something else"} for p in turns}
    marked = "SELECT persona_id FROM forgotten_conversations WHERE conversation_id = :c"
    assert scalar(engine, marked, c=turns[copy_id]) == copy_id, "a late retry stays refused"


def test_the_scan_misses_no_page(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(memory_service, "_PERSONA_SCAN_PAGE_SIZE", 1)
    found = [row["id"] for row in memory_service._list_all_owner_personas(engine)]  # noqa: SLF001
    assert found == [PERSONA, MEMBERS_OWN]

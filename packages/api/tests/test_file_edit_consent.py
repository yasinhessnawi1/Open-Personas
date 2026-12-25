"""Spec FV0 T12: the ``file_edit_uploads`` consent gate, through the real chain.

A community app: the real grant route (``POST /v1/personas/{id}/tools``, which runs
``grant_tool_consent``), the real persona update for a revoke, the real T8 store, the
real ``FileEditService`` and its real worker pool. The rows are read back as stored.

- Without the grant a persona's edit or rollback of a file the user uploaded is refused
  before the worker, with nothing recorded; granted, it is accepted; revoked, refused again.
- The user's own edits and rollbacks need no grant; nor do files the persona produced.
- A file registered lazily without a sidecar counts as uploaded.
- The grant writes what ``grant_tool_consent`` always wrote: the audit row and the
  persona's own consent fact.
"""

# ruff: noqa: PLC0415 - imports local to helpers.
from __future__ import annotations

from functools import partial
from typing import TYPE_CHECKING, Any

import pytest
import yaml
from fastapi.testclient import TestClient
from persona.files.errors import FileEditConsentRequiredError
from persona.files.model import FILE_EDIT_UPLOADS_CAPABILITY
from persona.files.operations import Rollback
from persona.tools.catalog import catalog_entry
from sqlalchemy import text
from test_file_edit_service import _app, _edit, _World

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder

_APPEND = {"op": "append_text", "text": "more\n"}


@pytest.fixture
def world(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[_World]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        yield _World(client, tmp_path / "work")


class _CountingEditor:
    """The real pool, counting every job the service asks of it."""

    def __init__(self, pool: Any) -> None:  # noqa: ANN401
        self.pool, self.jobs = pool, 0

    async def edit_file(self, data: bytes, **kwargs: Any) -> Any:  # noqa: ANN401
        self.jobs += 1
        return await self.pool.edit_file(data, **kwargs)

    async def parse(self, path: Any, **kwargs: Any) -> Any:  # noqa: ANN401
        self.jobs += 1
        return await self.pool.parse(path, **kwargs)


def _grant(world: _World) -> None:
    r = world.client.post(
        f"/v1/personas/{world.pid}/tools", json={"tool_name": FILE_EDIT_UPLOADS_CAPABILITY}
    )
    assert r.status_code == 200, r.text


def _revoke(world: _World) -> None:
    """Remove the grant as a user does: the persona's YAML without it."""
    detail = world.client.get(f"/v1/personas/{world.pid}").json()
    raw = yaml.safe_load(detail["yaml"])
    raw["tools"] = [t for t in raw.get("tools") or [] if t != FILE_EDIT_UPLOADS_CAPABILITY]
    r = world.client.patch(
        f"/v1/personas/{world.pid}", json={"yaml": yaml.safe_dump(raw, sort_keys=False)}
    )
    assert r.status_code == 200, r.text


def _rollback(world: _World, file: str, *, base: int, to: int, source: str, **seams: Any) -> Any:  # noqa: ANN401
    from persona_api.services.file_edit_service import FileActor

    actor = FileActor(
        source=source,  # type: ignore[arg-type]
        actor_id=world.owner if source == "user" else world.pid,
        conversation_id=world.conv,
    )
    return world.run(
        partial(
            world.service(**seams).rollback,
            owner_id=world.owner,
            persona_id=world.pid,
            file=file,
            rollback=Rollback(base_version=base, to_version=to),
            actor=actor,
        )
    )


def _versions(world: _World) -> list[tuple[int, str]]:
    (row,) = world.rows()
    return [(v["version"], v["source"]) for v in row["versions"]]


def test_the_capability_is_a_catalog_permission_named_as_the_contract_names_it() -> None:
    entry = catalog_entry(FILE_EDIT_UPLOADS_CAPABILITY)
    assert entry is not None
    assert entry.capability
    assert entry.keywords == ()  # never offered by the gap detector


def test_without_the_grant_a_persona_edit_of_an_upload_is_refused_before_the_worker(
    world: _World,
) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    files_before = sorted((world.workspace).rglob("*"))
    editor = _CountingEditor(world.state.document_parser)

    with pytest.raises(FileEditConsentRequiredError) as refused:
        world.edit(ref, _edit("txt", _APPEND), source="persona_self", editor=editor)

    assert refused.value.capability == FILE_EDIT_UPLOADS_CAPABILITY
    assert "uploaded by the user" in refused.value.message
    assert f"'{FILE_EDIT_UPLOADS_CAPABILITY}'" in refused.value.message
    assert editor.jobs == 0
    assert _versions(world) == [(1, "user")]
    assert sorted((world.workspace).rglob("*")) == files_before
    assert world.bytes_at(ref) == b"a\n"
    assert world.notices == []
    assert world.audit() == []


def test_granted_through_the_real_route_the_persona_edits_it_and_the_grant_is_audited(
    world: _World,
) -> None:
    from persona.audit import JSONLAuditLogger
    from persona.stores import SelfFactsStore

    ref = world.upload("notes.txt", b"a\n", "text/plain")
    _grant(world)

    detail = world.client.get(f"/v1/personas/{world.pid}").json()
    assert FILE_EDIT_UPLOADS_CAPABILITY in yaml.safe_load(detail["yaml"])["tools"]
    with world.state.rls_engine.connect() as conn:
        grants = conn.execute(
            text("SELECT target FROM audit_log WHERE action = 'persona.tool_grant'")
        ).all()
    assert [g[0] for g in grants] == [world.pid]
    consent = SelfFactsStore(
        backend=world.state.memory_backend, audit_logger=JSONLAuditLogger(world.workspace)
    ).history(world.pid, f"tool_consent::{FILE_EDIT_UPLOADS_CAPABILITY}")
    assert len(consent) == 1

    result = world.edit(ref, _edit("txt", _APPEND), source="persona_self")

    assert result.version.version == 2
    assert _versions(world) == [(1, "user"), (2, "persona_self")]
    assert world.bytes_at(ref) == b"a\nmore\n"


def test_revoked_the_persona_is_refused_again(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    _grant(world)
    world.edit(ref, _edit("txt", _APPEND), source="persona_self")
    _revoke(world)

    with pytest.raises(FileEditConsentRequiredError):
        world.edit(ref, _edit("txt", _APPEND, base=2), source="persona_self")
    assert _versions(world) == [(1, "user"), (2, "persona_self")]


def test_the_users_own_edit_needs_no_grant(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    assert world.edit(ref, _edit("txt", _APPEND)).version.version == 2


def test_a_file_the_persona_produced_needs_no_grant(world: _World) -> None:
    file_id = world.produce("draft.txt", b"a\n")
    result = world.edit(file_id, _edit("txt", _APPEND), source="persona_self")
    assert (result.file.origin, result.version.version) == ("produced", 2)


def test_rollback_is_gated_the_same_way(world: _World) -> None:
    ref = world.upload("notes.txt", b"a\n", "text/plain")
    world.edit(ref, _edit("txt", _APPEND))  # the user's edit: version 2
    editor = _CountingEditor(world.state.document_parser)

    with pytest.raises(FileEditConsentRequiredError):
        _rollback(world, ref, base=2, to=1, source="persona_self", editor=editor)
    assert editor.jobs == 0  # refused before the parse of version 1
    assert _versions(world) == [(1, "user"), (2, "user")]
    assert world.bytes_at(ref) == b"a\nmore\n"

    _grant(world)
    result = _rollback(world, ref, base=2, to=1, source="persona_self")
    assert (result.version.version, result.version.restored_from) == (3, 1)
    assert world.bytes_at(ref) == b"a\n"
    _revoke(world)
    # The user's own rollback needs no grant.
    assert _rollback(world, ref, base=3, to=2, source="user").version.version == 4


def test_a_file_registered_without_a_sidecar_counts_as_uploaded(world: _World) -> None:
    """Unknown provenance: the gate asks rather than let the persona change it."""
    target = world.workspace / world.owner / world.pid / "uploads" / "legacy.txt"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"a\n")

    with pytest.raises(FileEditConsentRequiredError):
        world.edit("uploads/legacy.txt", _edit("txt", _APPEND), source="persona_self")
    (row,) = world.rows()
    assert (row["origin"], row["legacy_ref"]) == ("uploaded", "uploads/legacy.txt")
    assert [v["version"] for v in row["versions"]] == [1]  # registered, not edited
    _grant(world)
    assert (
        world.edit(
            "uploads/legacy.txt", _edit("txt", _APPEND), source="persona_self"
        ).version.version
        == 2
    )

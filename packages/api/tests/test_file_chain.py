"""Spec FV0 T16, community: the real chain (criterion 7) and the criterion 4 proof.

A community app (its SQLite store, local ``FileStorage``, real worker pool, real channel and
JSONL tool audit), the real chat route and loop, with only the model scripted
(``_file_chain.ScriptedModel``). The cases are in ``_file_chain``; the Postgres suite runs
the same ones in ``integration/test_file_chain_postgres.py``.

- Every kind: ``file_inspect``, then ``file_edit`` from the head in one turn, applied by
  ``FileEditService`` in a worker; a version row with its provenance, the engine's bytes
  stored, one ``file.version`` frame and one audit line; the next turn's ``file_render``
  reads the new head.
- A user's rollback through the route is the persona's next read (criterion 4).
- A user's edit makes the persona's edit stale; it is refused with the head, re-read and
  redone (criterion 3).
- An uploaded file: both doors refuse in lockstep without the grant; with it the edit
  lands (criterion 5, Review B).
- A by-name ref and the staged mirror record no version at their path; a mangled delete
  leaves the persona's version (Review B).
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

import pytest
import yaml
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
from test_file_edit_service import _app, _World

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

    from persona.stores.embedder import Embedder


@pytest.fixture
def chain(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, embedder: Embedder) -> Iterator[Chain]:
    with TestClient(_app(tmp_path, monkeypatch, embedder)) as client:
        world = _World(client, tmp_path / "work")
        _allow_file_write(client, world.pid)
        log = tmp_path / "audit" / f"{world.pid}.tools.jsonl"

        def _audit() -> list[dict[str, Any]]:
            if not log.exists():
                return []
            return [
                json.loads(x) for x in log.read_text(encoding="utf-8").splitlines() if x.strip()
            ]

        yield Chain(
            client,
            owner=world.owner,
            persona_id=world.pid,
            conversation_id=world.conv,
            audit=_audit,
        )


def _allow_file_write(client: TestClient, persona_id: str) -> None:
    """``file_edit`` follows ``file_write`` (D-FV0-26): the persona is allowed to write."""
    raw = yaml.safe_load(client.get(f"/v1/personas/{persona_id}").json()["yaml"])
    raw["tools"] = [*(raw.get("tools") or []), "file_write"]
    r = client.patch(
        f"/v1/personas/{persona_id}", json={"yaml": yaml.safe_dump(raw, sort_keys=False)}
    )
    assert r.status_code == 200, r.text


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

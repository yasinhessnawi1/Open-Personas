"""Spec FV0 T16, Postgres: a persona's edit of an indexed document, through to search.

T11's hosted world (``test_document_edit_index``): the app role under RLS, the real
``document_ingest`` job on the real A0 worker, into the real ``memory_chunks``, and
retrieval through the turn's own ``build_document_context``. The edit is the persona's, in a
real chat turn with only the model scripted (``_file_chain``).

The worker runs in the test process. This is the deploy's shape: the repo has no separate
job-worker process (the A0 worker is ``background.worker_root.InProcessWorker``, started in
the API's lifespan; ``background/run_worker.py`` runs agentic runs, not jobs). The process
boundary itself is T11's cross-process test: a real second Python process writing the old
version's chunks after the edit, which retrieval never returns.
"""

from __future__ import annotations

import pytest
import yaml
from _file_chain import Chain
from test_document_edit_index import _A, _LINES, _World, world  # noqa: F401

pytestmark = pytest.mark.integration


def test_a_persona_edit_of_an_indexed_document_is_searched_as_its_new_text(
    world: _World,  # noqa: F811
) -> None:
    headers = {"Authorization": f"Bearer {_A}"}
    raw = yaml.safe_load(
        world.client.get(f"/v1/personas/{world.pid}", headers=headers).json()["yaml"]
    )
    raw["tools"] = [*(raw.get("tools") or []), "file_write"]
    patched = world.client.patch(
        f"/v1/personas/{world.pid}",
        json={"yaml": yaml.safe_dump(raw, sort_keys=False)},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    chain = Chain(
        world.client,
        owner=_A,
        persona_id=world.pid,
        conversation_id=world.conv,
        audit=list,
        headers=headers,
    )
    _, ref = world.upload()
    world.index()
    assert world.search()
    assert all("oldword" in t for t in world.search())
    chain.grant()
    lines = [f"Line {n} newword. " + "newword " * 60 for n in range(_LINES)]
    rewrite = {"op": "replace_lines", "start_line": 1, "end_line": _LINES, "lines": lines}

    seen = chain.turn(
        [
            ("file_inspect", {"file": ref}),
            ("file_edit", {"file": ref, "base_version": 1, "operations": [rewrite]}),
        ]
    )

    assert seen[1][1].startswith("Saved notes.txt as version 2."), seen[1][1]
    v2 = chain.versions(chain.file_for(ref))[-1]
    assert (v2.version, v2.source, v2.actor) == (2, "persona_self", world.pid)
    assert world.chunks() == []  # the old version's chunks went with the edit
    assert [f["version"] for f in chain.frames()] == [2]

    world.index()  # the real document_ingest job, on the real A0 worker

    stored = world.chunks()
    assert stored
    assert {version for _, version in stored} == {"2"}
    found = world.search()
    assert found
    assert all("newword" in t and "oldword" not in t for t in found)

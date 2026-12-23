"""R9-360: the review marks its deferred lines delivered only after the digest is built.

``GET /v1/autonomy/review`` folds the deferred chatter (over-cap progress lines) into
"done". It used to claim those lines (mark them delivered) first and build the digest
after, so any error during the build answered 500 and the claimed lines were gone for
good. Now it reads the undelivered lines without marking them, builds the digest, and
marks exactly the lines it showed, by id, last. A line that arrives during the build
stays undelivered; two reviews at once may both show a line, and none is lost; a mark
that fails is logged and the review still answers (the lines show again next time).

No database: the deferred store is an in-memory fake with the real store's contract and
the builder's other reads are faked; the real-Postgres store tests live in
``tests/integration/test_deferred_digest_store``.
"""

# ruff: noqa: ARG001, ARG002 (fakes keep the real signatures; `no_database` orders fixtures)
from __future__ import annotations

import asyncio
import threading
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from loguru import logger as _loguru_logger
from persona_api.digest import DeferredDigestItem, MorningDigest
from persona_api.digest import builder as builder_mod
from persona_api.routes import autonomy as autonomy_mod

_OWNER = "owner-r9-360"
_NOW = datetime(2026, 7, 6, 7, 0, tzinfo=UTC)
_EARLIER = _NOW - timedelta(hours=8)
_LINES = ("Kai tidied the reading list", "Kai checked two fares")
_LATE_LINE = "Kai filed a receipt while the review was being built"


class _BuildFailedError(Exception):
    """Stands in for a driver error raised by one of the digest's reads."""


class _MarkFailedError(Exception):
    """Stands in for a driver error raised by the final mark."""


class _Row:
    def __init__(self, row_id: str, content: str, created_at: datetime) -> None:
        self.id = row_id
        self.content = content
        self.created_at = created_at
        self.delivered_at: datetime | None = None


class _MemoryDeferred:
    """The deferred store's contract over a list, shared by every instance (one table)."""

    rows: list[_Row] = []
    mark_calls: list[list[str]] = []
    fail_mark = False

    def __init__(self, engine: object) -> None:
        self._engine = engine

    @classmethod
    def reset(cls) -> None:
        cls.rows = [_Row(f"d{i}", text, _EARLIER) for i, text in enumerate(_LINES)]
        cls.mark_calls = []
        cls.fail_mark = False

    @classmethod
    def add(cls, row_id: str, content: str) -> None:
        cls.rows.append(_Row(row_id, content, _NOW))

    @classmethod
    def undelivered_contents(cls) -> list[str]:
        return [r.content for r in cls.rows if r.delivered_at is None]

    def read_undelivered(self, owner_id: str) -> list[DeferredDigestItem]:
        return [
            DeferredDigestItem(
                id=r.id,
                persona_id="kai",
                content=r.content,
                created_at=r.created_at,
                deferred_reason="progress",
            )
            for r in self.rows
            if r.delivered_at is None
        ]

    def mark_delivered(self, owner_id: str, ids: Sequence[str], *, now: datetime) -> int:
        if type(self).fail_mark:
            raise _MarkFailedError("connection reset")
        type(self).mark_calls.append(list(ids))
        marked = 0
        for row in self.rows:
            if row.id in ids and row.delivered_at is None:
                row.delivered_at = now
                marked += 1
        return marked


class _NoTasks:
    def list_recent_terminal(self, *, limit: int) -> list[object]:
        return []


class _NoneHeld:
    def __init__(self, engine: object) -> None:
        self._engine = engine

    def held_for_owner(self, owner_id: str) -> list[object]:
        return []


@pytest.fixture
def no_database(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Every durable read of the digest, faked; the deferred store is in memory."""
    _MemoryDeferred.reset()
    monkeypatch.setattr(builder_mod, "list_attention", lambda *_a, **_k: [])
    monkeypatch.setattr(builder_mod, "APITaskStateReader", lambda *_a, **_k: _NoTasks())
    monkeypatch.setattr(builder_mod, "TaskStore", lambda *_a, **_k: None)
    monkeypatch.setattr(builder_mod, "CheckpointStore", lambda *_a, **_k: None)
    monkeypatch.setattr(builder_mod, "_ran_because_for_tasks", lambda *_a, **_k: {})
    monkeypatch.setattr(builder_mod, "InitiativeLedger", _NoneHeld)
    monkeypatch.setattr(
        builder_mod.occurrences_service,
        "list_occurrences",
        lambda *_a, **_k: SimpleNamespace(occurrences=[]),
    )
    monkeypatch.setattr(builder_mod, "_resolve_names", lambda *_a, **_k: {"kai": "Kai"})
    monkeypatch.setattr(autonomy_mod, "DeferredDigestStore", _MemoryDeferred)
    monkeypatch.setattr(autonomy_mod, "ApiWellbeingSubjectCheck", lambda *_a: object())
    monkeypatch.setattr(autonomy_mod, "datetime", SimpleNamespace(now=lambda _tz: _NOW))
    yield
    _MemoryDeferred.reset()


@pytest.fixture
def warnings() -> Iterator[list[str]]:
    captured: list[str] = []
    sink_id = _loguru_logger.add(lambda msg: captured.append(str(msg)), level="WARNING")
    try:
        yield captured
    finally:
        _loguru_logger.remove(sink_id)


def _review() -> MorningDigest:
    """Call the review endpoint the way FastAPI does, with a graph store present."""
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(rls_engine=object(), graph_store=object(), config=None)
        )
    )
    return asyncio.run(
        autonomy_mod.get_review(request, user=SimpleNamespace(id=_OWNER))  # type: ignore[arg-type]
    )


def _done(digest: MorningDigest) -> list[str]:
    section = next((s for s in digest.sections if s.kind == "done"), None)
    return [] if section is None else [i.title for i in section.items]


def test_a_build_error_leaves_the_lines_undelivered_and_a_later_review_shows_them(
    no_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _attention_down(*_a: object, **_k: object) -> list[object]:
        raise _BuildFailedError("attention read failed")

    monkeypatch.setattr(builder_mod, "list_attention", _attention_down)
    with pytest.raises(_BuildFailedError):
        _review()

    assert _MemoryDeferred.undelivered_contents() == list(_LINES)  # nothing was lost
    assert _MemoryDeferred.mark_calls == []

    monkeypatch.setattr(builder_mod, "list_attention", lambda *_a, **_k: [])
    assert _done(_review()) == list(_LINES)
    assert _MemoryDeferred.undelivered_contents() == []


def test_a_successful_review_marks_exactly_the_lines_it_showed(no_database: None) -> None:
    digest = _review()

    assert _done(digest) == list(_LINES)
    assert _MemoryDeferred.mark_calls == [["d0", "d1"]]
    assert _MemoryDeferred.undelivered_contents() == []
    assert _done(_review()) == []  # shown once: the next review has nothing deferred
    assert _MemoryDeferred.mark_calls == [["d0", "d1"]]  # and marks nothing


def test_a_line_that_arrives_during_the_build_stays_undelivered(
    no_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    def _attention_while_a_line_arrives(*_a: object, **_k: object) -> list[object]:
        _MemoryDeferred.add("late", _LATE_LINE)
        return []

    monkeypatch.setattr(builder_mod, "list_attention", _attention_while_a_line_arrives)
    digest = _review()

    assert _done(digest) == list(_LINES)
    assert _MemoryDeferred.undelivered_contents() == [_LATE_LINE]

    monkeypatch.setattr(builder_mod, "list_attention", lambda *_a, **_k: [])
    assert _done(_review()) == [_LATE_LINE]


def test_two_reviews_at_once_both_show_the_lines_and_none_is_lost(
    no_database: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second tab's review runs whole while the first is mid-build: both read the lines
    before either marks them, so both show them (accepted), and every line ends delivered
    exactly once (the second mark finds them delivered and changes nothing)."""
    second: list[MorningDigest] = []
    started = threading.Event()

    def _attention_with_a_second_tab(*_a: object, **_k: object) -> list[object]:
        if not started.is_set():
            started.set()
            tab = threading.Thread(target=lambda: second.append(_review()))
            tab.start()
            tab.join()
        return []

    monkeypatch.setattr(builder_mod, "list_attention", _attention_with_a_second_tab)
    first = _review()

    assert _done(second[0]) == list(_LINES)
    assert _done(first) == list(_LINES)
    assert _MemoryDeferred.undelivered_contents() == []
    delivered = {r.id: r.delivered_at for r in _MemoryDeferred.rows}
    assert delivered == {"d0": _NOW, "d1": _NOW}


def test_a_failing_mark_still_answers_and_the_lines_show_again(
    no_database: None, warnings: list[str]
) -> None:
    _MemoryDeferred.fail_mark = True

    digest = _review()

    assert _done(digest) == list(_LINES)
    assert _MemoryDeferred.undelivered_contents() == list(_LINES)
    relevant = [w for w in warnings if "deferred" in w]
    assert len(relevant) == 1
    assert _OWNER in relevant[0]
    assert "2" in relevant[0]  # the count of lines left undelivered
    assert "_MarkFailedError" in relevant[0]
    assert "connection reset" not in relevant[0]
    assert all(line not in relevant[0] for line in _LINES)  # no line text in the log

    _MemoryDeferred.fail_mark = False
    assert _done(_review()) == list(_LINES)
    assert _MemoryDeferred.undelivered_contents() == []


def test_with_nothing_deferred_the_review_marks_nothing(no_database: None) -> None:
    _MemoryDeferred.rows = []

    assert _done(_review()) == []
    assert _MemoryDeferred.mark_calls == []
